"""M3 evidence bundles, test protection, differential/fuzz checks and verdicts.

This module is the deterministic core of "automatic evidence and acceptance":
it turns existing test results, differential/fuzz comparisons between the
interpreted baseline and a candidate (native kernel or patched file), and a
same-machine benchmark into an EvidenceBundle with a pass / fail /
insufficient_evidence verdict. No LLM is involved.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

from .record import sha256_file, utc_now_iso

SCHEMA = "keel.m3.evidence.v1"
TEST_MANIFEST_SCHEMA = "keel.m3.test-manifest.v1"
SPEEDUP_THRESHOLD = 1.2
MANUAL_TOLERANCE_PCT = 15.0


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    ).encode("utf-8")


def _bundle_id(candidate: Mapping[str, Any], baseline: Mapping[str, Any]) -> str:
    digest = hashlib.sha256(
        _canonical({"schema": SCHEMA, "candidate": dict(candidate), "baseline": dict(baseline)})
    ).hexdigest()
    return f"e_{digest[:12]}"


def _fmt(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _tail(text: str, limit: int = 1200) -> str:
    stripped = (text or "").strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[-limit:]


# ---------------------------------------------------------------------------
# Test protection (manifest of test file hashes)


def snapshot_tests(tests_dir: str | Path) -> dict[str, str]:
    """Hash every non-cache file under the tests directory (posix rel paths)."""
    root = Path(tests_dir)
    hashes: dict[str, str] = {}
    if not root.is_dir():
        return hashes
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part == "__pycache__" or part.startswith(".") for part in rel.parts):
            continue
        if path.suffix == ".pyc":
            continue
        hashes[rel.as_posix()] = sha256_file(path)
    return hashes


def write_test_manifest(
    tests_dir: str | Path, out: str | Path | None = None
) -> dict[str, Any]:
    """Record the current test file hashes; optionally write them to `out`."""
    root = Path(tests_dir)
    if not root.is_dir():
        raise ValueError(f"tests directory not found: {root}")
    manifest: dict[str, Any] = {
        "schema": TEST_MANIFEST_SCHEMA,
        "files": snapshot_tests(root),
    }
    if out is not None:
        dest = Path(out)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return manifest


def _coerce_manifest(manifest: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(manifest, Mapping):
        raise ValueError("invalid test manifest: expected an object")
    if "schema" in manifest:
        if manifest.get("schema") != TEST_MANIFEST_SCHEMA:
            raise ValueError(
                f"invalid test manifest schema: {manifest.get('schema')!r}"
            )
        files = manifest.get("files")
    else:
        files = manifest
    if not isinstance(files, Mapping):
        raise ValueError("invalid test manifest: missing `files` mapping")
    result: dict[str, str] = {}
    for path, digest in files.items():
        if (
            not isinstance(path, str)
            or not path
            or not isinstance(digest, str)
            or not digest.startswith("sha256:")
        ):
            raise ValueError("invalid test manifest entry")
        result[path] = digest
    return result


def load_test_manifest(path: str | Path) -> dict[str, str]:
    """Load and validate a test manifest file, returning its files mapping."""
    source = Path(path)
    try:
        raw = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read test manifest {source}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid test manifest JSON: {exc}") from exc
    if not isinstance(data, Mapping) or data.get("schema") != TEST_MANIFEST_SCHEMA:
        raise ValueError(
            f"invalid test manifest schema in {source}: {data.get('schema') if isinstance(data, Mapping) else type(data).__name__!r}"
        )
    return _coerce_manifest(data)


def check_protection(
    tests_dir: str | Path, baseline: Mapping[str, str]
) -> dict[str, Any]:
    """Compare current test files against the baseline manifest."""
    files = _coerce_manifest(dict(baseline))
    current = snapshot_tests(tests_dir)
    modified = sorted(
        path
        for path, digest in files.items()
        if path in current and current[path] != digest
    )
    missing = sorted(path for path in files if path not in current)
    added = sorted(path for path in current if path not in files)
    return {
        "checked": True,
        "protected": not modified and not missing,
        "modified": modified,
        "missing": missing,
        "added": added,
    }


# ---------------------------------------------------------------------------
# Existing test suite discovery and sandboxed execution


def discover_test_files(tests_dir: str | Path) -> list[Path]:
    root = Path(tests_dir)
    if not root.is_dir():
        return []
    found: list[Path] = []
    for path in sorted(root.rglob("*.py")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part == "__pycache__" or part.startswith(".") for part in rel.parts):
            continue
        name = path.name
        if name.startswith("test") or name.endswith("_test.py"):
            found.append(path)
    return found


def pytest_available() -> bool:
    return importlib.util.find_spec("pytest") is not None


def wants_pytest(project_dir: str | Path, tests_dir: str | Path) -> bool:
    project = Path(project_dir)
    tests = Path(tests_dir)
    for directory in (project, tests):
        if directory.is_dir() and (
            (directory / "conftest.py").is_file()
            or (directory / "pytest.ini").is_file()
        ):
            return True
    pyproject = project / "pyproject.toml"
    if pyproject.is_file():
        try:
            if "[tool.pytest" in pyproject.read_text(encoding="utf-8"):
                return True
        except OSError:
            pass
    for name in ("setup.cfg", "tox.ini"):
        config = project / name
        if config.is_file():
            try:
                text = config.read_text(encoding="utf-8")
            except OSError:
                continue
            if "[tool:pytest]" in text or (name == "tox.ini" and "[pytest]" in text):
                return True
    return False


def choose_runner(project_dir: str | Path, tests_dir: str | Path) -> str:
    if wants_pytest(project_dir, tests_dir) and pytest_available():
        return "pytest"
    return "unittest"


def parse_unittest_output(text: str, returncode: int | None) -> dict[str, Any]:
    combined = text or ""
    ran = re.search(r"Ran (\d+) tests? in", combined)
    total = int(ran.group(1)) if ran else 0

    def metric(pattern: str, scope: str) -> int:
        match = re.search(pattern, scope or "")
        return int(match.group(1)) if match else 0

    ok_match = re.search(r"(?m)^OK(?: \((.*)\))?\s*$", combined)
    failed_match = re.search(r"(?m)^FAILED \(([^)]*)\)\s*$", combined)
    metrics = " ".join(
        part
        for part in (
            failed_match.group(1) if failed_match else "",
            ok_match.group(1) if ok_match and ok_match.group(1) else "",
        )
        if part
    )
    failed = metric(r"failures=(\d+)", metrics)
    errors = metric(r"errors=(\d+)", metrics)
    skipped = metric(r"skipped=(\d+)", metrics)
    expected_failures = metric(r"expected failures=(\d+)", metrics)
    unexpected_successes = metric(r"unexpected successes=(\d+)", metrics)
    passed = max(0, total - failed - errors - skipped - expected_failures)

    if total == 0:
        status = "no_tests" if returncode == 0 else "error"
    elif returncode != 0 or failed or errors or unexpected_successes:
        status = "fail" if (failed or errors or unexpected_successes or ran) else "error"
    elif ran and ok_match:
        status = "pass"
    else:
        status = "error"
    return {
        "status": status,
        "total": total,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
    }


def parse_pytest_output(text: str, returncode: int | None) -> dict[str, Any]:
    combined = text or ""

    def count(label: str) -> int:
        match = re.search(rf"(\d+) {label}\b", combined)
        return int(match.group(1)) if match else 0

    passed = count("passed")
    failed = count("failed")
    errors = count(r"errors?")
    skipped = count("skipped")
    xfailed = count("xfailed")
    xpassed = count("xpassed")
    total = passed + failed + errors + skipped + xfailed + xpassed
    if total == 0:
        status = "no_tests" if returncode == 0 else "error"
    elif returncode != 0 or failed or errors or xpassed:
        status = "fail"
    else:
        status = "pass"
    return {
        "status": status,
        "total": total,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped + xfailed,
    }


def _run_sandboxed(
    command: list[str],
    *,
    cwd: Path,
    timeout: float,
    env_extra: Mapping[str, str] | None = None,
    use_sandbox: bool = True,
) -> dict[str, Any]:
    work = Path(tempfile.mkdtemp(prefix="keel-evidence-")).resolve()
    try:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = str(work)
        env["TEMP"] = str(work)
        env["TMP"] = str(work)
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(cwd) + ((os.pathsep + existing) if existing else "")
        if env_extra:
            env.update(env_extra)
        plan = None
        if use_sandbox:
            from .sandbox import build_sandbox

            plan = build_sandbox(command, workspace=cwd, writable_dir=work)
            argv = list(plan.argv)
            strength = plan.strength
            pass_fds = plan.pass_fds
        else:
            argv = list(command)
            strength = "none"
            pass_fds = ()
        try:
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(cwd),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    pass_fds=pass_fds,
                )
            finally:
                if plan is not None:
                    plan.close()
        except OSError as exc:
            return {
                "returncode": None,
                "stdout": "",
                "stderr": "",
                "timed_out": False,
                "sandbox_strength": strength,
                "error": f"{type(exc).__name__}: {exc}",
            }
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = "", ""
        return {
            "returncode": proc.returncode,
            "stdout": stdout or "",
            "stderr": stderr or "",
            "timed_out": timed_out,
            "sandbox_strength": strength,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_test_suite(
    project_dir: str | Path,
    tests_dir: str | Path,
    *,
    manifest: Mapping[str, Any] | None = None,
    timeout: float = 120.0,
    use_sandbox: bool = True,
) -> dict[str, Any]:
    """Discover and run existing tests in a sandbox; return structured counts.

    Test protection: when a manifest is supplied, any modified or missing
    protected test file rejects the run (`status: rejected`, protected false)
    before tests are counted as evidence. New test files are supplementary and
    reported in `added_tests`.
    """
    project = Path(project_dir).resolve()
    tests = Path(tests_dir)
    if manifest is not None:
        try:
            baseline = _coerce_manifest(manifest)
        except ValueError as exc:
            return _tests_base(
                "rejected",
                detail=f"test protection error: {exc}",
                protected=False,
            )
        protection = check_protection(tests, baseline)
    else:
        protection = {
            "checked": False,
            "protected": None,
            "modified": [],
            "missing": [],
            "added": [],
        }
    runner = choose_runner(project, tests)
    base = _tests_base(
        "no_tests",
        runner=runner,
        protected=protection["protected"],
        modified=protection["modified"],
        missing=protection["missing"],
        added=protection["added"],
    )
    if protection["checked"] and not protection["protected"]:
        parts = []
        if protection["modified"]:
            parts.append("modified: " + ", ".join(protection["modified"]))
        if protection["missing"]:
            parts.append("missing: " + ", ".join(protection["missing"]))
        base["status"] = "rejected"
        base["detail"] = "test protection rejected protected test files (" + "; ".join(parts) + ")"
        return base
    if not tests.is_dir():
        base["detail"] = f"tests directory not found: {tests}"
        return base
    if not discover_test_files(tests):
        base["detail"] = f"no test files found in {tests}"
        return base
    if runner == "pytest":
        command = [sys.executable, "-B", "-m", "pytest", "-q", str(tests)]
    else:
        command = [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(tests)]

    completed = _run_sandboxed(
        command,
        cwd=project,
        timeout=timeout,
        use_sandbox=use_sandbox,
    )
    base["sandbox_strength"] = completed.get("sandbox_strength")
    if completed.get("error"):
        base["status"] = "error"
        base["detail"] = f"test runner could not start: {completed['error']}"
        return base
    if completed.get("timed_out"):
        base["status"] = "error"
        base["detail"] = f"test suite timed out after {timeout}s"
        return base
    combined = (completed.get("stdout") or "") + "\n" + (completed.get("stderr") or "")
    parser = parse_pytest_output if runner == "pytest" else parse_unittest_output
    parsed = parser(combined, completed.get("returncode"))
    base.update(
        {
            "status": parsed["status"],
            "total": parsed["total"],
            "passed": parsed["passed"],
            "failed": parsed["failed"],
            "errors": parsed["errors"],
            "skipped": parsed["skipped"],
            "detail": _tail(combined),
        }
    )
    return base


def _tests_base(
    status: str,
    *,
    runner: str = "unittest",
    detail: str = "",
    protected: bool | None = None,
    modified: list[str] | None = None,
    missing: list[str] | None = None,
    added: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "runner": runner,
        "source": "existing",
        "status": status,
        "total": 0,
        "passed": 0,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
        "protected": protected,
        "modified_tests": list(modified or []),
        "missing_tests": list(missing or []),
        "added_tests": list(added or []),
        "detail": detail,
        "sandbox_strength": None,
    }


# ---------------------------------------------------------------------------
# Sandboxed differential / fuzz / guard / benchmark evaluation


def _run_eval_child(mode: str, config: Mapping[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
    from .sandbox import build_sandbox

    child_config = dict(config)
    child_config["mode"] = mode
    workspace = Path(child_config.get("workspace") or Path.cwd()).resolve()
    work = Path(tempfile.mkdtemp(prefix="keel-eval-")).resolve()
    try:
        config_path = work / "eval_config.json"
        result_path = work / "eval_result.json"
        config_path.write_text(
            json.dumps(child_config, ensure_ascii=False), encoding="utf-8"
        )
        command = [
            sys.executable,
            "-B",
            "-m",
            "keel._evidence_child",
            str(config_path),
            str(result_path),
        ]
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = str(work)
        env["TEMP"] = str(work)
        env["TMP"] = str(work)
        src_root = str(Path(__file__).resolve().parents[1])
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = src_root + ((os.pathsep + existing) if existing else "")
        plan = build_sandbox(command, workspace=workspace, writable_dir=work)
        try:
            try:
                proc = subprocess.Popen(
                    list(plan.argv),
                    cwd=str(workspace),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    pass_fds=plan.pass_fds,
                )
            finally:
                plan.close()
        except OSError as exc:
            return {
                "error": f"evaluation child could not start: {type(exc).__name__}: {exc}"
            }
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = "", ""
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
                if isinstance(result, dict):
                    if result.get("error"):
                        return {"error": str(result["error"])}
                    return result
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                pass
        if timed_out:
            return {"error": f"evaluation child timed out after {timeout}s"}
        detail = _tail((stderr or "") + "\n" + (stdout or ""), 500)
        return {
            "error": (
                f"evaluation child produced no result (exit {proc.returncode}): "
                f"{detail or 'no output'}"
            )
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_kernel_evaluation(
    config: Mapping[str, Any], *, timeout: float = 60.0
) -> dict[str, Any]:
    """Evaluate a native kernel candidate vs interpreted Python in a sandbox."""
    return _run_eval_child("kernel", config, timeout=timeout)


def run_patch_evaluation(
    config: Mapping[str, Any], *, timeout: float = 60.0
) -> dict[str, Any]:
    """Evaluate a candidate Python file vs the baseline function in a sandbox."""
    return _run_eval_child("patch", config, timeout=timeout)


def _normalize_shapes(shapes: Any) -> list[list[int]]:
    if not isinstance(shapes, list) or not shapes:
        raise ValueError("shapes must be a non-empty list of dimension lists")
    normalized: list[list[int]] = []
    for shape in shapes:
        if not isinstance(shape, list) or not shape:
            raise ValueError("each shape must be a non-empty list of integers")
        dims: list[int] = []
        for dim in shape:
            if isinstance(dim, bool) or not isinstance(dim, int) or dim <= 0:
                raise ValueError("shape dimensions must be positive integers")
            dims.append(int(dim))
        normalized.append(dims)
    return normalized


def _failed_evaluation(candidate_kind: str, threshold: float, error: str) -> dict[str, Any]:
    oracle = (
        "interpreted_python_vs_kernel"
        if candidate_kind == "kernel"
        else "baseline_vs_candidate"
    )
    return {
        "differential": {
            "oracle": oracle,
            "cases": 0,
            "mismatches": 0,
            "status": "error",
            "detail": error,
            "details": [],
        },
        "fuzz": {
            "cases": 0,
            "mismatches": 0,
            "crashes": 0,
            "guard_cases": 0,
            "guard_rejections": 0,
            "guard_failures": 0,
            "status": "error",
            "detail": error,
            "details": [],
        },
        "bench": {
            "unit": "median_ms",
            "same_machine": True,
            "reps": 0,
            "baseline": None,
            "candidate": None,
            "speedup": 0.0,
            "threshold": threshold,
            "accepted": False,
            "manual": None,
            "status": "not_applicable" if candidate_kind == "patch" else "error",
            "detail": error,
        },
        "fallback": {"triggered": 0, "reasons": {}},
    }


def build_evidence(
    *,
    script: str | Path,
    tests_dir: str | Path | None = None,
    test_manifest: Mapping[str, Any] | str | Path | None = None,
    kernel_path: str | Path | None = None,
    candidate_path: str | Path | None = None,
    function: str | None = None,
    line: int | None = None,
    shapes: list[list[int]] | None = None,
    arg_spec: list[Mapping[str, Any]] | None = None,
    cache_dir: str | Path | None = None,
    workspace: str | Path | None = None,
    baseline_entry: str | None = None,
    bench_reps: int = 7,
    manual_reps: int = 9,
    threshold: float = SPEEDUP_THRESHOLD,
    tolerance_pct: float = MANUAL_TOLERANCE_PCT,
    seed: int = 7,
    tests_timeout: float = 120.0,
    eval_timeout: float = 60.0,
) -> dict[str, Any]:
    """Assemble a complete EvidenceBundle for a kernel or patch candidate.

    Steps: (1) run the existing test suite (with optional manifest-based test
    protection), (2) evaluate the candidate against the interpreted baseline
    in a sandbox (differential + fuzz + guard, plus benchmark for kernels),
    (3) compute the verdict and return the bundle. Input problems raise
    ValueError so the CLI can report usage errors (exit 2).
    """
    from . import optflow

    if kernel_path is not None and candidate_path is not None:
        raise ValueError("pass either --kernel or --candidate, not both")

    workspace_path = Path(workspace).resolve() if workspace is not None else Path.cwd().resolve()
    script_text = str(script).replace(os.sep, "/")
    script_path = Path(script)
    if not script_path.is_absolute():
        script_path = workspace_path / script_path
    script_path = script_path.resolve()
    if not script_path.is_file():
        raise ValueError(f"script not found: {script}")
    code_hash = sha256_file(script_path)

    def _cached_plans() -> list[dict[str, Any]]:
        cache_root = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else optflow.cache_dir_for(workspace_path)
        )
        hardware, platform_info = optflow.environment()
        return optflow.load_plans(cache_root, code_hash, hardware, platform_info)

    cache_plan: dict[str, Any] | None = None
    if kernel_path is None and candidate_path is None:
        for plan in _cached_plans():
            if function is not None and plan.get("function") != function:
                continue
            if line is not None and int(plan.get("line", -1)) != int(line):
                continue
            cache_plan = plan
            break
        if cache_plan is None:
            raise ValueError(
                f"no cached kernel found for {script_text}; run `keel run` to prepare one "
                "or pass --kernel / --candidate"
            )
        kernel_path = cache_plan["kernel_path"]

    loaded_manifest: dict[str, str] | None = None
    if test_manifest is not None:
        if isinstance(test_manifest, (str, Path)):
            loaded_manifest = load_test_manifest(test_manifest)
        else:
            loaded_manifest = _coerce_manifest(test_manifest)

    tests_path: Path
    if tests_dir is None:
        tests_path = script_path.parent / "tests"
    else:
        tests_path = Path(tests_dir)
        if not tests_path.is_absolute():
            tests_path = workspace_path / tests_path

    kind = "kernel" if kernel_path is not None else "patch"
    resolved_function = function
    resolved_line = line
    resolved_shapes = _normalize_shapes(shapes) if shapes is not None else None
    resolved_arg_spec: list[dict[str, Any]] | None = None
    if arg_spec is not None:
        if not isinstance(arg_spec, list) or not arg_spec:
            raise ValueError("arg_spec must be a non-empty list")
        cleaned_specs: list[dict[str, Any]] = []
        for spec in arg_spec:
            if not isinstance(spec, Mapping):
                raise ValueError("each arg_spec entry must be an object")
            if spec.get("type") not in ("float", "int", "bool", "list", "tuple"):
                raise ValueError(f"arg_spec has unsupported type: {spec.get('type')!r}")
            cleaned_specs.append(dict(spec))
        resolved_arg_spec = cleaned_specs
    resolved_kernel: Path | None = None
    resolved_candidate: Path | None = None

    if kernel_path is not None:
        resolved_kernel = Path(kernel_path)
        if not resolved_kernel.is_absolute():
            resolved_kernel = workspace_path / resolved_kernel
        resolved_kernel = resolved_kernel.resolve()
        if not resolved_kernel.is_file():
            raise ValueError(f"kernel not found: {kernel_path}")
        if cache_plan is not None:
            resolved_function = resolved_function or cache_plan.get("function")
            if resolved_line is None:
                resolved_line = int(cache_plan["line"])
            if resolved_shapes is None:
                resolved_shapes = _normalize_shapes(cache_plan.get("shapes"))
        elif resolved_function is None or resolved_line is None or resolved_shapes is None:
            for plan in _cached_plans():
                if resolved_function is not None and plan.get("function") != resolved_function:
                    continue
                if resolved_line is not None and int(plan.get("line", -1)) != int(resolved_line):
                    continue
                cache_plan = plan
                break
            if cache_plan is not None:
                resolved_function = resolved_function or cache_plan.get("function")
                if resolved_line is None:
                    resolved_line = int(cache_plan["line"])
                if resolved_shapes is None:
                    resolved_shapes = _normalize_shapes(cache_plan.get("shapes"))
        if not resolved_function:
            raise ValueError("--function is required for a kernel candidate")
        if resolved_shapes is None:
            raise ValueError("--shapes is required for a kernel candidate")
    else:
        resolved_candidate = Path(candidate_path)  # type: ignore[arg-type]
        if not resolved_candidate.is_absolute():
            resolved_candidate = workspace_path / resolved_candidate
        resolved_candidate = resolved_candidate.resolve()
        if not resolved_candidate.is_file():
            raise ValueError(f"candidate not found: {candidate_path}")
        if not resolved_function:
            raise ValueError("--function is required for a patch candidate")
        if resolved_shapes is None and resolved_arg_spec is None:
            raise ValueError("--shapes or arg_spec is required for a patch candidate")

    # ---- checks: existing tests ------------------------------------------
    tests_result = run_test_suite(
        workspace_path,
        tests_path,
        manifest=loaded_manifest,
        timeout=tests_timeout,
    )

    # ---- checks: differential / fuzz / guard / benchmark -----------------
    if kind == "kernel":
        eval_config: dict[str, Any] = {
            "mode": "kernel",
            "script": str(script_path),
            "function": resolved_function,
            "line": int(resolved_line) if resolved_line is not None else None,
            "kernel_path": str(resolved_kernel),
            "shapes": resolved_shapes,
            "workspace": str(workspace_path),
            "seed": int(seed),
            "bench_reps": int(bench_reps),
            "manual_reps": int(manual_reps),
            "threshold": float(threshold),
            "tolerance_pct": float(tolerance_pct),
        }
    else:
        eval_config = {
            "mode": "patch",
            "script": str(script_path),
            "candidate": str(resolved_candidate),
            "function": resolved_function,
            "line": int(resolved_line) if resolved_line is not None else None,
            "shapes": resolved_shapes,
            "arg_spec": resolved_arg_spec,
            "workspace": str(workspace_path),
            "seed": int(seed),
            "threshold": float(threshold),
        }
    try:
        evaluated = _run_eval_child(kind, eval_config, timeout=eval_timeout)
    except Exception as exc:  # noqa: BLE001 - evaluation failure becomes evidence
        evaluated = {"error": f"{type(exc).__name__}: {exc}"}
    if evaluated.get("error") or "differential" not in evaluated:
        evaluated = _failed_evaluation(
            kind, float(threshold), str(evaluated.get("error") or "evaluation child returned an incomplete result")
        )

    checks = {
        "tests": tests_result,
        "differential": evaluated["differential"],
        "fuzz": evaluated["fuzz"],
        "bench": evaluated["bench"],
    }
    fallback = evaluated.get("fallback") or {"triggered": 0, "reasons": {}}

    if kind == "kernel":
        candidate: dict[str, Any] = {
            "kind": "kernel",
            "kernel_path": str(resolved_kernel),
            "kernel_sha": sha256_file(resolved_kernel),  # type: ignore[arg-type]
            "patch_sha": None,
            "function": resolved_function,
            "line": int(resolved_line) if resolved_line is not None else None,
            "shapes": resolved_shapes,
        }
    else:
        candidate = {
            "kind": "patch",
            "candidate_path": str(candidate_path),
            "patch_sha": sha256_file(resolved_candidate),  # type: ignore[arg-type]
            "kernel_path": None,
            "kernel_sha": None,
            "function": resolved_function,
            "line": int(resolved_line) if resolved_line is not None else None,
            "shapes": resolved_shapes,
        }
        if resolved_arg_spec is not None:
            candidate["arg_spec"] = resolved_arg_spec
    baseline = {
        "entry": baseline_entry if baseline_entry is not None else script_text,
        "code_hash": code_hash,
        "run_id": None,
    }
    return make_bundle(
        candidate=candidate,
        baseline=baseline,
        checks=checks,
        fallback=fallback,
    )


def compute_verdict(checks: Mapping[str, Any], candidate_kind: str = "kernel") -> tuple[str, list[str]]:
    """Return (verdict, reasons) from the checks section of a bundle.

    Any failed check is a hard `fail`; otherwise missing/unavailable evidence
    yields `insufficient_evidence`; only complete, passing evidence is `pass`.
    """
    failures: list[str] = []
    missing: list[str] = []

    tests = checks.get("tests") or {}
    status = tests.get("status")
    if status == "rejected":
        files = list(tests.get("modified_tests") or []) + list(tests.get("missing_tests") or [])
        detail = ", ".join(str(item) for item in files)
        failures.append(
            "test protection rejected: protected test files modified/missing"
            + (f": {detail}" if detail else "")
        )
    elif status == "fail":
        failures.append(
            "tests failed: "
            f"{tests.get('failed', 0)} failed, {tests.get('errors', 0)} errors, "
            f"{tests.get('passed', 0)}/{tests.get('total', 0)} passed"
        )
    elif status == "error":
        missing.append(f"tests did not complete: {_text(tests.get('detail')) or 'error'}")
    elif status == "no_tests" or not status:
        missing.append("no tests found (existing test suite is required evidence)")
    elif status != "pass":
        missing.append(f"tests evidence unavailable (status {status!r})")
    if tests.get("protected") is False and status != "rejected":
        files = ", ".join(str(item) for item in tests.get("modified_tests") or [])
        failures.append(
            "test protection flagged modified test files"
            + (f": {files}" if files else "")
        )

    differential = checks.get("differential") or {}
    diff_status = differential.get("status")
    mismatches = int(differential.get("mismatches") or 0)
    if diff_status == "fail" or mismatches > 0:
        detail = ""
        details = differential.get("details") or []
        if details and isinstance(details[0], dict):
            detail = str(details[0].get("reason") or "")
        failures.append(
            f"differential mismatch: {mismatches}/{differential.get('cases', 0)} cases differ"
            + (f" ({detail})" if detail else "")
        )
    elif diff_status == "error" or diff_status != "pass" or int(differential.get("cases") or 0) <= 0:
        missing.append(
            "differential evidence missing or failed to run"
            + (f": {_text(differential.get('detail') or differential.get('reason'))}" if differential.get("detail") or differential.get("reason") else "")
        )

    fuzz = checks.get("fuzz") or {}
    fuzz_status = fuzz.get("status")
    fuzz_mismatches = int(fuzz.get("mismatches") or 0)
    fuzz_crashes = int(fuzz.get("crashes") or 0)
    guard_failures = int(fuzz.get("guard_failures") or 0)
    if fuzz_status == "fail" or fuzz_mismatches > 0 or fuzz_crashes > 0 or guard_failures > 0:
        failures.append(
            "fuzz failed: "
            f"{fuzz_mismatches} mismatches, {fuzz_crashes} crashes, "
            f"{guard_failures} guard failures"
        )
    elif fuzz_status == "error" or fuzz_status != "pass" or int(fuzz.get("cases") or 0) <= 0:
        missing.append(
            "fuzz evidence missing or failed to run"
            + (f": {_text(fuzz.get('detail') or fuzz.get('reason'))}" if fuzz.get("detail") or fuzz.get("reason") else "")
        )

    bench = checks.get("bench") or {}
    bench_status = bench.get("status")
    if candidate_kind == "kernel":
        if bench_status == "fail" or bench.get("accepted") is False:
            speedup = bench.get("speedup")
            threshold = bench.get("threshold", SPEEDUP_THRESHOLD)
            failures.append(
                f"benchmark failed: speedup {speedup}x below threshold {threshold}x"
            )
        elif bench_status == "error" or bench_status not in ("pass",):
            missing.append(
                "benchmark evidence missing or failed to run"
                + (f": {_text(bench.get('detail') or bench.get('reason'))}" if bench.get("detail") or bench.get("reason") else "")
            )
        manual = bench.get("manual")
        if isinstance(manual, dict):
            if manual.get("within_tolerance") is False:
                failures.append(
                    "manual benchmark mismatch: reported speedup "
                    f"{bench.get('speedup')}x differs from manual {manual.get('speedup')}x "
                    f"by {manual.get('relative_error_pct')}% "
                    f"(tolerance {manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT)}%)"
                )
        elif bench_status == "pass":
            missing.append("manual benchmark check missing")
    elif candidate_kind == "patch":
        if bench_status not in ("not_applicable", None):
            if bench_status == "fail" or bench.get("accepted") is False:
                failures.append(
                    f"benchmark failed: speedup {bench.get('speedup')}x below threshold "
                    f"{bench.get('threshold', SPEEDUP_THRESHOLD)}x"
                )
    elif candidate_kind == "bytecode":
        if bench_status == "fail" or bench.get("accepted") is False:
            speedup = bench.get("speedup")
            threshold = bench.get("threshold", SPEEDUP_THRESHOLD)
            detail = (
                f"speedup {speedup}x below threshold {threshold}x"
                if speedup is not None
                else (bench.get("detail") or bench.get("reason") or "benchmark failed")
            )
            failures.append(f"benchmark failed: {detail}")
        elif bench_status == "error" or bench_status not in ("pass",):
            missing.append(
                "benchmark evidence missing or failed to run"
                + (
                    f": {_text(bench.get('detail') or bench.get('reason'))}"
                    if bench.get("detail") or bench.get("reason")
                    else ""
                )
            )

    if failures:
        return "fail", failures
    if missing:
        return "insufficient_evidence", missing
    return "pass", []


def make_bundle(
    *,
    candidate: Mapping[str, Any],
    baseline: Mapping[str, Any],
    checks: Mapping[str, Any],
    fallback: Mapping[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build a complete EvidenceBundle JSON object with a deterministic id."""
    kind = str(candidate.get("kind") or "kernel")
    verdict, reasons = compute_verdict(checks, kind)
    fallback_payload = dict(fallback) if isinstance(fallback, Mapping) else {}
    fallback_payload.setdefault("triggered", 0)
    fallback_payload.setdefault("reasons", {})
    return {
        "schema": SCHEMA,
        "bundle_id": _bundle_id(candidate, baseline),
        "created_at": created_at or utc_now_iso(),
        "candidate": dict(candidate),
        "baseline": dict(baseline),
        "checks": dict(checks),
        "fallback": fallback_payload,
        "verdict": verdict,
        "reasons": reasons,
    }


def _candidate_line(candidate: Mapping[str, Any]) -> str:
    kind = _fmt(candidate.get("kind"))
    function = _fmt(candidate.get("function"))
    line = candidate.get("line")
    location = f"`{function}`" + (f" (line {line})" if line is not None else "")
    if kind == "patch":
        artifact = f"candidate `{_fmt(candidate.get('candidate_path'))}` — `{_fmt(candidate.get('patch_sha'))}`"
    elif kind == "bytecode":
        artifact = (
            f"bytecode candidate `{_fmt(candidate.get('candidate_id'))}` "
            f"({_fmt(candidate.get('candidate_kind'))}) — "
            f"`{_fmt(candidate.get('kernel_path'))}` — `{_fmt(candidate.get('kernel_sha'))}`"
        )
    else:
        artifact = f"kernel `{_fmt(candidate.get('kernel_path'))}` — `{_fmt(candidate.get('kernel_sha'))}`"
    return f"{kind} {location} — {artifact}"


def _bench_summary(bench: Mapping[str, Any]) -> str:
    status = bench.get("status")
    if status == "not_applicable":
        return "not applicable (patch candidate)"
    parts = [
        f"speedup {_fmt(bench.get('speedup'))}x (threshold {_fmt(bench.get('threshold'))}x, "
        f"accepted {_fmt(bench.get('accepted'))})"
    ]
    manual = bench.get("manual")
    if isinstance(manual, dict):
        parts.append(
            f"manual {_fmt(manual.get('speedup'))}x, "
            f"error {_fmt(manual.get('relative_error_pct'))}% "
            f"≤ {_fmt(manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT))}%"
            if manual.get("within_tolerance")
            else f"manual {_fmt(manual.get('speedup'))}x, "
            f"error {_fmt(manual.get('relative_error_pct'))}% "
            f"> {_fmt(manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT))}%"
        )
    return "; ".join(parts)


def _detail_lines(details: Any, limit: int = 5) -> list[str]:
    if not isinstance(details, list) or not details:
        return ["  - none"]
    lines = []
    for item in details[:limit]:
        if isinstance(item, dict):
            prefix = f"{item.get('suite', 'case')} #{item.get('case')}"
            if item.get("shape") is not None:
                prefix += f" shape {item.get('shape')}"
            reason = item.get("reason") or (
                f"mismatch: expected {item.get('expected')!r}, got {item.get('actual')!r}"
            )
            lines.append(f"  - {prefix}: {reason}")
        else:
            lines.append(f"  - {item}")
    if len(details) > limit:
        lines.append(f"  - … {len(details) - limit} more")
    return lines


def render_markdown(bundle: Mapping[str, Any]) -> str:
    """Render an EvidenceBundle as a human-readable markdown report."""
    candidate = bundle.get("candidate") or {}
    baseline = bundle.get("baseline") or {}
    checks = bundle.get("checks") or {}
    tests = checks.get("tests") or {}
    differential = checks.get("differential") or {}
    fuzz = checks.get("fuzz") or {}
    bench = checks.get("bench") or {}
    fallback = bundle.get("fallback") or {}
    verdict = bundle.get("verdict")

    lines = [
        f"# EvidenceBundle {bundle.get('bundle_id')}",
        "",
        f"- **Schema**: `{bundle.get('schema')}`",
        f"- **Created**: `{bundle.get('created_at')}`",
        f"- **Verdict**: `{verdict}`",
        f"- **Candidate**: {_candidate_line(candidate)}",
        f"- **Baseline**: `{_fmt(baseline.get('entry'))}` — `{_fmt(baseline.get('code_hash'))}`"
        + (f" (run `{baseline.get('run_id')}`)" if baseline.get("run_id") else ""),
        "",
        "## Checks",
        "",
        "| Check | Status | Summary |",
        "|---|---|---|",
        f"| Tests | `{_fmt(tests.get('status'))}` | "
        f"{tests.get('passed', 0)} passed, {tests.get('failed', 0)} failed, "
        f"{tests.get('errors', 0)} errors, {tests.get('skipped', 0)} skipped "
        f"({_fmt(tests.get('runner'))}) |",
        f"| Differential | `{_fmt(differential.get('status'))}` | "
        f"{differential.get('cases', 0)} cases, {differential.get('mismatches', 0)} mismatches "
        f"({_fmt(differential.get('oracle'))}) |",
        f"| Fuzz | `{_fmt(fuzz.get('status'))}` | "
        f"{fuzz.get('cases', 0)} cases, {fuzz.get('mismatches', 0)} mismatches, "
        f"{fuzz.get('crashes', 0)} crashes, guard rejections "
        f"{fuzz.get('guard_rejections', 0)}/{fuzz.get('guard_cases', 0)} |",
        f"| Benchmark | `{_fmt(bench.get('status'))}` | {_bench_summary(bench)} |",
        "",
        "## Tests",
        "",
        f"- **Runner**: `{_fmt(tests.get('runner'))}` (source: {_fmt(tests.get('source'))})",
        f"- **Counts**: total {tests.get('total', 0)}, passed {tests.get('passed', 0)}, "
        f"failed {tests.get('failed', 0)}, errors {tests.get('errors', 0)}, "
        f"skipped {tests.get('skipped', 0)}",
        f"- **Protection**: protected `{_fmt(tests.get('protected'))}`; "
        f"modified {tests.get('modified_tests') or []}; "
        f"missing {tests.get('missing_tests') or []}; "
        f"added {tests.get('added_tests') or []}",
    ]
    if tests.get("detail"):
        lines.append(f"- **Detail**: `{tests.get('detail')}`")
    lines.extend(
        [
            "",
            "## Differential",
            "",
            f"- **Oracle**: `{_fmt(differential.get('oracle'))}`",
            f"- **Cases**: {differential.get('cases', 0)}, mismatches {differential.get('mismatches', 0)}",
            "- **Details**:",
            *_detail_lines(differential.get("details")),
            "",
            "## Fuzz",
            "",
            f"- **Cases**: {fuzz.get('cases', 0)}, mismatches {fuzz.get('mismatches', 0)}, "
            f"crashes {fuzz.get('crashes', 0)}",
            f"- **Guard**: {fuzz.get('guard_cases', 0)} cases, "
            f"{fuzz.get('guard_rejections', 0)} rejections, "
            f"{fuzz.get('guard_failures', 0)} failures",
            "- **Details**:",
            *_detail_lines(fuzz.get("details")),
            "",
            "## Benchmark",
            "",
            f"- **Status**: `{_fmt(bench.get('status'))}`, same_machine `{_fmt(bench.get('same_machine'))}`, "
            f"reps {bench.get('reps', 0)}",
            f"- **Median ms**: baseline `{_fmt(bench.get('baseline'))}`, "
            f"candidate `{_fmt(bench.get('candidate'))}`",
            f"- **Speedup**: `{_fmt(bench.get('speedup'))}x` "
            f"(threshold `{_fmt(bench.get('threshold'))}x`, accepted `{_fmt(bench.get('accepted'))}`)",
        ]
    )
    manual = bench.get("manual")
    if isinstance(manual, dict):
        lines.append(
            f"- **Manual check**: speedup `{_fmt(manual.get('speedup'))}x`, "
            f"relative error `{_fmt(manual.get('relative_error_pct'))}%` "
            f"(tolerance `{_fmt(manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT))}%`), "
            f"within_tolerance `{_fmt(manual.get('within_tolerance'))}`"
        )
    elif bench.get("status") != "not_applicable":
        lines.append("- **Manual check**: none")
    lines.extend(
        [
            "",
            "## Fallback",
            "",
            f"- **Triggered**: {fallback.get('triggered', 0)}",
            "- **Reasons**:",
        ]
    )
    reasons_map = fallback.get("reasons") or {}
    if isinstance(reasons_map, dict) and reasons_map:
        for key, count in sorted(reasons_map.items()):
            lines.append(f"  - `{key}`: {count}")
    else:
        lines.append("  - none")
    lines.extend(["", "## Reasons", ""])
    verdict_reasons = bundle.get("reasons") or []
    if verdict_reasons:
        for reason in verdict_reasons:
            lines.append(f"- {reason}")
    else:
        lines.append("- none")
    lines.append("")
    return "\n".join(lines)
