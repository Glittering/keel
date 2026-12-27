"""Run a plain Python script under the Keel sandbox and produce a RunRecord.

M1 scope: default-safe execution, quotas, observation, records and reports.
No source modification, no native acceleration, no LLM/agent calls.

Quota enforcement:
- wall: parent polls elapsed time and SIGKILLs the process group.
- CPU: child RLIMIT_CPU (soft=ceil(cpu_ms/1000), hard=soft+1) -> SIGXCPU.
- memory: parent samples RSS (ps) and SIGKILLs above mem_mb (macOS 27 rejects
  lowering RLIMIT_AS/DATA; see findings.md F002).
"""

from __future__ import annotations

import json
import math
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

from . import advice as _advice
from . import optflow
from . import record as _record
from .policy import Policy
from .report import render_markdown, render_summary
from .sandbox import build_sandbox

_PS_BIN: str | None = None


class RunResult:
    __slots__ = ("record", "exit_code", "report_markdown", "summary", "verbose_summary")

    def __init__(
        self,
        record: dict[str, Any],
        exit_code: int,
        report_markdown: str,
        summary: str,
        verbose_summary: str = "",
    ) -> None:
        self.record = record
        self.exit_code = exit_code
        self.report_markdown = report_markdown
        self.summary = summary
        self.verbose_summary = verbose_summary


def _ps_bin() -> str:
    global _PS_BIN
    if _PS_BIN is None:
        _PS_BIN = shutil.which("ps") or "/bin/ps"
    return _PS_BIN


def _make_cpu_limit(soft_seconds: int):
    def _apply() -> None:
        resource.setrlimit(resource.RLIMIT_CPU, (soft_seconds, soft_seconds + 1))

    return _apply


def _terminated_by_signal(returncode: int) -> int | None:
    """Signal number that terminated the process, including wrapper exit codes.

    POSIX subprocesses report -signal; wrappers such as bwrap exit with
    128+signal when their child dies by signal.
    """
    if returncode < 0:
        return -returncode
    if 128 < returncode <= 192:
        return returncode - 128
    return None


def _parse_ps_cpu_ms(text: str) -> float:
    """Parse `ps -o time=` output (M:SS.cc, HH:MM:SS, or D-HH:MM:SS) to ms."""
    text = text.strip()
    if not text:
        return 0.0
    days = 0
    if "-" in text:
        day_part, text = text.split("-", 1)
        try:
            days = int(day_part)
        except ValueError:
            return 0.0
    try:
        parts = [float(p) for p in text.split(":")]
    except ValueError:
        return 0.0
    if not parts:
        return 0.0
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60.0 + part
    return (days * 86400.0 + seconds) * 1000.0


def _sample_group_usage_kb_ms(pid: int) -> tuple[int, float]:
    """Sum RSS (KB) and CPU time (ms) across process group `pid`."""
    rss_total = 0
    cpu_total = 0.0
    try:
        completed = subprocess.run(
            [_ps_bin(), "-axo", "rss=,time=,pgid="],
            capture_output=True,
            text=True,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is not None and completed.returncode == 0:
        for line in completed.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                pgid = int(parts[-1])
                rss = int(parts[0])
            except ValueError:
                continue
            if pgid == pid:
                rss_total += rss
                cpu_total += _parse_ps_cpu_ms(" ".join(parts[1:-1]))
        if rss_total > 0:
            return rss_total, cpu_total
    # Fallback for platforms where pgid listing fails: leader only.
    try:
        completed = subprocess.run(
            [_ps_bin(), "-o", "rss=,time=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return 0, 0.0
    if completed.returncode != 0:
        return 0, 0.0
    line = completed.stdout.strip()
    if not line:
        return 0, 0.0
    parts = line.split(None, 1)
    try:
        return int(parts[0]), (_parse_ps_cpu_ms(parts[1]) if len(parts) > 1 else 0.0)
    except ValueError:
        return 0, 0.0


def _sample_rss_kb(pid: int) -> int:
    """Resident set size (KB) of the process group led by pid, or 0.

    macOS sandbox-exec execs Python so the leader is the process; Linux bwrap
    forks Python as a child in the same process group.  Summing every group
    member keeps memory quotas effective on both backends.
    """
    return _sample_group_usage_kb_ms(pid)[0]

def _kill_group(pid: int, sig: int = signal.SIGKILL) -> None:
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


def _reap(pid: int) -> tuple[int, Any]:
    while True:
        try:
            _, status, rusage = os.wait4(pid, 0)
            break
        except InterruptedError:
            continue
    return os.waitstatus_to_exitcode(status), rusage


def _wait_with_limits(
    proc: subprocess.Popen, policy: Policy, started: float
) -> tuple[int, Any, str | None, float]:
    """Wait for proc while enforcing wall and memory quotas.

    Returns (returncode, rusage, reason, peak_rss_mb_sampled).
    """
    reason: str | None = None
    peak_rss_kb = 0
    next_probe = 0.0
    # Sampling spawns `ps`; default-quota runs should not pay for 5 probes in a
    # short hot run. Tight memory budgets keep the 20ms probe cadence.
    probe_interval = 0.02 if policy.mem_mb <= 256 else 0.1

    while True:
        try:
            pid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
        except InterruptedError:
            continue
        if pid != 0:
            proc.returncode = os.waitstatus_to_exitcode(status)
            return proc.returncode, rusage, reason, peak_rss_kb / 1024.0

        now = time.monotonic()
        elapsed_ms = (now - started) * 1000.0
        if policy.wall_ms is not None and elapsed_ms >= policy.wall_ms:
            reason = "timeout"
            _kill_group(proc.pid)
            break

        if now >= next_probe:
            rss_kb, cpu_sample_ms = _sample_group_usage_kb_ms(proc.pid)
            if rss_kb > peak_rss_kb:
                peak_rss_kb = rss_kb
            if rss_kb / 1024.0 > policy.mem_mb:
                reason = "memory_limit"
                _kill_group(proc.pid)
                break
            # RLIMIT_CPU is the primary mechanism, but sandbox-exec on macOS
            # and bwrap on Linux may not deliver SIGXCPU reliably; enforce the
            # same quota from group CPU time as a backstop.
            if policy.cpu_ms is not None and policy.cpu_ms > 0 and cpu_sample_ms >= policy.cpu_ms:
                reason = "cpu_limit"
                # SIGKILL avoids races with a zombie already reaped by a
                # grace-period probe; the record reports SIGXCPU semantics.
                _kill_group(proc.pid)
                break
            next_probe = now + probe_interval

        # Short poll interval keeps hot runs snappy while still checking
        # wall/CPU/memory quotas promptly; RSS probes stay at 100ms cadence.
        time.sleep(0.002)

    returncode, rusage = _reap(proc.pid)
    proc.returncode = returncode
    if reason is not None and returncode == 0:
        # The process exited cleanly on its own between our check and the kill.
        reason = None
    return returncode, rusage, reason, peak_rss_kb / 1024.0


def _exit_info(returncode: int) -> dict[str, Any]:
    if returncode < 0:
        sig = -returncode
        code = 128 + sig
        exit_signal: int | None = sig
    else:
        code = returncode
        exit_signal = _terminated_by_signal(returncode)
    if returncode == 0:
        status = "ok"
    elif exit_signal is not None:
        status = "signaled"
    else:
        status = "error"
    return {
        "code": code,
        "signal": exit_signal,
        "timeout": False,
        "cpu_limit": False,
        "memory_limit": False,
        "reason": None,
        "_status": status,
    }


def _rusage_peak_mem_mb(rusage: Any) -> float:
    if sys.platform == "darwin":
        return rusage.ru_maxrss / (1024.0 * 1024.0)
    return rusage.ru_maxrss / 1024.0


def _discover_aot_dir(workspace: Path, entry_abs: Path) -> Path | None:
    """Auto-discover `.keel-aot/manifest.json` or `keel.aot/manifest.json`.

    Search order: script's directory first (nearest to the entry script), then
    the workspace root.  Explicit `--aot` / `KEEL_AOT_DIR` always bypass this.
    """
    roots: list[Path] = []
    for root in (entry_abs.parent, workspace):
        try:
            resolved = root.resolve()
        except OSError:
            resolved = root
        if resolved not in roots:
            roots.append(resolved)
    for root in roots:
        for name in (".keel-aot", "keel.aot"):
            candidate = root / name
            if (candidate / "manifest.json").is_file():
                return candidate
    return None


def _core1_compile_error_record(
    *,
    entry_arg: str,
    code_hash: str,
    workspace: Path,
    policy: Policy,
    error: Exception,
    message: str,
    elapsed_ms: float,
    c_source: str = "",
    c_path: str = "",
) -> dict[str, Any]:
    return {
        "run_id": _record.new_run_id(),
        "created_at": _record.utc_now_iso(),
        "entry": entry_arg,
        "code_hash": code_hash,
        "policy_version": policy.version,
        "workspace": str(workspace),
        "backend": _record.backend_info(),
        "execution_backend": "core1-native",
        "core_version": 1,
        "sandbox": {
            "strength": "none",
            "kind": "unbuilt",
            "network": policy.network,
            "workspace": policy.workspace,
        },
        "quota": {
            "wall_ms": 0 if policy.wall_ms is None else policy.wall_ms,
            "cpu_ms": 0 if policy.cpu_ms is None else policy.cpu_ms,
            "mem_mb": policy.mem_mb,
        },
        "quota_used": {"wall_ms": round(elapsed_ms, 2), "cpu_ms": 0.0, "peak_mem_mb": 0.0},
        "exit": {
            "code": 1,
            "signal": None,
            "timeout": False,
            "cpu_limit": False,
            "memory_limit": False,
            "reason": "compile_error",
        },
        "status": "compile_error",
        "profile": None,
        "hotspot_source": "core1-native",
        "trace_digest": None,
        "exception": {
            "type": type(error).__name__,
            "message": message,
            "traceback": str(getattr(error, "stderr", "") or ""),
        },
        "artifacts": [],
        "warnings": [],
        "core_check": {"schema": "keel.m9.corecheck.v1", "ok": True, "diagnostics": []},
        "core1": {
            "backend": "core1-native",
            "core_version": 1,
            "source_hash": code_hash,
            "cache": {"hit": False, "key": None, "reason": None},
            "compile": {
                "status": "error",
                "ms": round(elapsed_ms, 3),
                "error": message,
                "reason": message,
                "c_path": c_path,
            },
            "compiler": {},
            "run": {"value": None, "error_code": "core.compile_error"},
        },
        "optimization": {
            "status": "compile_error",
            "backend": "core1-native",
            "reason": message,
        },
    }


def _sandbox_read_paths(policy: Policy, extra_paths: Iterable[Path | str] = ()) -> object:
    """Keep restricted-policy read roots while adding Keel's validated runtime artifacts.

    M13-P4.2 restricts ordinary runs to runtime roots + workspace + tmp. Warm
    bytecode/AOT/Core-1 kernels live in the validated Keel cache/AOT directory
    (which may be overridden via KEEL_CACHE_DIR/--aot), so they must remain
    readable for dlopen/exec; this only grants read access to Keel's own
    content-verified artifacts, never to arbitrary user paths.
    """
    if policy.read_paths is None:
        return None
    paths = list(policy.read_paths)
    for item in extra_paths:
        if item is None:
            continue
        text = str(item)
        if text and text not in paths:
            paths.append(text)
    return tuple(paths)


def _run_core1_script(
    entry_arg: str,
    entry_abs: Path,
    source: str,
    *,
    policy: Policy,
    out_dir: str | Path | None,
    force_profile: bool,
    quiet: bool,
    profile_startup_flag: bool,
) -> RunResult:
    del force_profile, profile_startup_flag
    from .corelang.native import NativeCompileError, _decode_result, _parse_error_code
    from .corelang.native_cache import compile_native_cached

    workspace = Path.cwd().resolve()
    code_hash = _record.sha256_file(entry_abs)
    out_path = Path(out_dir) if out_dir is not None else _record.default_out_dir()
    out_path.mkdir(parents=True, exist_ok=True)
    report_path = out_path / "report.md"
    records_path = out_path / "runs.jsonl"
    profile_dest = out_path / "profile.json"
    if profile_dest.exists():
        profile_dest.unlink()
    traces_dest = out_path / "bytecode_traces.json"
    if traces_dest.exists():
        traces_dest.unlink()

    t_compile0 = time.monotonic()
    try:
        cached = compile_native_cached(source, filename=entry_arg, workspace=workspace)
    except NativeCompileError as exc:
        elapsed_ms = (time.monotonic() - t_compile0) * 1000.0
        rec = _core1_compile_error_record(
            entry_arg=entry_arg,
            code_hash=code_hash,
            workspace=workspace,
            policy=policy,
            error=exc,
            message=exc.message,
            elapsed_ms=elapsed_ms,
            c_source=getattr(exc, "c_source", ""),
            c_path=getattr(exc, "c_path", ""),
        )
        artifacts = [str(report_path)]
        if getattr(exc, "c_path", ""):
            artifacts.append(str(exc.c_path))
        rec["artifacts"] = artifacts
        markdown = render_markdown(rec)
        report_path.write_text(markdown, encoding="utf-8")
        _record.append_jsonl(records_path, rec)
        summary = render_summary(rec, report_path=report_path, record_path=records_path)
        verbose_summary = render_summary(
            rec, report_path=report_path, record_path=records_path, verbose=True
        )
        return RunResult(
            record=rec,
            exit_code=1,
            report_markdown=markdown,
            summary=summary,
            verbose_summary=verbose_summary,
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="keel-core1-run-")).resolve()
    value: Any = None
    error_code: str | None = None
    stderr_text = ""
    reason: str | None = None
    returncode = 0
    try:
        result_path = tmp_dir / "result.txt"
        stderr_path = tmp_dir / "stderr.txt"
        t_sandbox0 = time.monotonic()
        sandbox_plan = build_sandbox(
            [str(cached.exe_path)],
            workspace=workspace,
            writable_dir=tmp_dir,
            allow_network=policy.network == "allow",
            allow_workspace_write=policy.workspace == "rw",
            read_paths=_sandbox_read_paths(policy, (getattr(cached, "cache_dir", None),)),
            write_paths=policy.write_paths,
            allow_subprocess=policy.subprocess == "allow",
        )
        sandbox_build_ms = (time.monotonic() - t_sandbox0) * 1000.0
        env = os.environ.copy()
        env["KEEL_CORE1_RESULT_FILE"] = str(result_path)
        env["TMPDIR"] = str(tmp_dir)
        env["TEMP"] = str(tmp_dir)
        env["TMP"] = str(tmp_dir)
        cpu_soft_seconds = (
            None if policy.cpu_ms is None else max(1, math.ceil(policy.cpu_ms / 1000.0))
        )
        started = time.monotonic()
        stderr_fh = open(stderr_path, "wb")
        try:
            try:
                proc = subprocess.Popen(
                    list(sandbox_plan.argv),
                    cwd=str(workspace),
                    env=env,
                    start_new_session=True,
                    preexec_fn=None if cpu_soft_seconds is None else _make_cpu_limit(cpu_soft_seconds),
                    stdout=subprocess.DEVNULL if quiet else None,
                    stderr=subprocess.DEVNULL if quiet else stderr_fh,
                    pass_fds=sandbox_plan.pass_fds,
                )
            finally:
                sandbox_plan.close()
            try:
                returncode, rusage, reason, sampled_peak_mb = _wait_with_limits(
                    proc, policy, started
                )
            except BaseException:
                _kill_group(proc.pid)
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
                raise
        finally:
            stderr_fh.close()
        wall_ms = (time.monotonic() - started) * 1000.0
        if stderr_path.is_file():
            try:
                stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                stderr_text = ""
        error_code = _parse_error_code(stderr_text)
        if returncode == 0 and reason is None and error_code is None and result_path.is_file():
            try:
                raw = result_path.read_text(encoding="utf-8", errors="replace")
                if raw.strip() != "":
                    value = _decode_result(raw, cached.ret_type)
            except (OSError, ValueError):
                value = None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    compile_ms = cached.compile_ms

    cpu_ms = (rusage.ru_utime + rusage.ru_stime) * 1000.0
    if reason == "cpu_limit" and policy.cpu_ms is not None and cpu_ms < policy.cpu_ms:
        cpu_ms = float(policy.cpu_ms)
    term_sig = _terminated_by_signal(returncode)
    if reason is None and term_sig == int(signal.SIGXCPU):
        reason = "cpu_limit"
    elif (
        reason is None
        and policy.cpu_ms is not None
        and term_sig == int(signal.SIGKILL)
        and cpu_ms >= policy.cpu_ms
    ):
        reason = "cpu_limit"

    exit_info = _exit_info(returncode)
    status = exit_info.pop("_status")
    if error_code is not None:
        exit_info["error_code"] = error_code
    if reason == "cpu_limit":
        exit_info["signal"] = int(signal.SIGXCPU)
        exit_info["code"] = 128 + int(signal.SIGXCPU)
        status = "cpu_limit"
    if reason is not None:
        exit_info["reason"] = reason
        exit_info["timeout"] = reason == "timeout"
        exit_info["cpu_limit"] = reason == "cpu_limit"
        exit_info["memory_limit"] = reason == "memory_limit"
        status = reason

    exception = None
    if error_code is not None:
        exception = {
            "type": "CoreRuntimeError",
            "message": error_code,
            "traceback": stderr_text.strip(),
        }
    elif returncode != 0 and reason is None:
        detail = stderr_text.strip().splitlines()[-1] if stderr_text.strip() else f"退出码 {returncode}"
        exception = {
            "type": "CoreExitError",
            "message": detail,
            "traceback": stderr_text.strip(),
        }

    if not quiet and stderr_text:
        try:
            sys.stderr.write(stderr_text)
            sys.stderr.flush()
        except OSError:
            pass

    peak_mem_mb = max(_rusage_peak_mem_mb(rusage), sampled_peak_mb)

    rec: dict[str, Any] = {
        "run_id": _record.new_run_id(),
        "created_at": _record.utc_now_iso(),
        "entry": entry_arg,
        "code_hash": code_hash,
        "policy_version": policy.version,
        "workspace": str(workspace),
        "backend": _record.backend_info(),
        "execution_backend": "core1-native",
        "core_version": 1,
        "sandbox": {
            "strength": sandbox_plan.strength,
            "kind": sandbox_plan.kind,
            "network": policy.network,
            "workspace": policy.workspace,
        },
        "quota": {
            "wall_ms": 0 if policy.wall_ms is None else policy.wall_ms,
            "cpu_ms": 0 if policy.cpu_ms is None else policy.cpu_ms,
            "mem_mb": policy.mem_mb,
        },
        "quota_used": {
            "wall_ms": round(wall_ms, 2),
            "cpu_ms": round(cpu_ms, 2),
            "peak_mem_mb": round(peak_mem_mb, 2),
        },
        "exit": exit_info,
        "status": status,
        "profile": None,
        "hotspot_source": "core1-native",
        "trace_digest": None,
        "exception": exception,
        "artifacts": [str(report_path)],
        "warnings": [sandbox_plan.warn] if sandbox_plan.warn else [],
        "core_check": {"schema": "keel.m9.corecheck.v1", "ok": True, "diagnostics": []},
        "core1": {
            "backend": "core1-native",
            "core_version": 1,
            "source_hash": code_hash,
            "cache": cached.cache_info,
            "compile": cached.compile_info,
            "compiler": cached.compiler,
            "flags": list(cached.compile_flags),
            "sandbox": {
                "strength": sandbox_plan.strength,
                "kind": sandbox_plan.kind,
                "build_ms": round(sandbox_build_ms, 3),
            },
            "run": {
                "value": value,
                "error_code": error_code,
                "ret_type": cached.ret_type,
                "stderr": stderr_text.strip(),
            },
        },
        "optimization": {
            "status": cached.status,
            "backend": "core1-native",
            "cache": cached.cache_info,
            "compile": cached.compile_info,
            "compiler": cached.compiler,
        },
        "advice": {
            "schema": _advice.SCHEMA,
            "available": False,
            "accelerated": [],
            "not_accelerated": [],
        },
    }
    rec["compile_ms"] = round(compile_ms, 3)

    markdown = render_markdown(rec)
    report_path.write_text(markdown, encoding="utf-8")
    _record.append_jsonl(records_path, rec)
    summary = render_summary(rec, report_path=report_path, record_path=records_path)
    verbose_summary = render_summary(
        rec, report_path=report_path, record_path=records_path, verbose=True
    )
    return RunResult(
        record=rec,
        exit_code=exit_info["code"],
        report_markdown=markdown,
        summary=summary,
        verbose_summary=verbose_summary,
    )


def run_script(
    entry: str | Path,
    *,
    policy: Policy | None = None,
    out_dir: str | Path | None = None,
    force_profile: bool = False,
    quiet: bool = False,
    aot_dir: str | Path | None = None,
    no_aot: bool = False,
    profile_startup: bool = False,
    observe_libs: list[str] | tuple[str, ...] | None = None,
) -> RunResult:
    policy = policy or Policy()
    observe_targets = [
        str(item).strip()
        for item in (observe_libs or [])
        if isinstance(item, str) and str(item).strip()
    ]
    entry_arg = str(entry)
    workspace = Path.cwd().resolve()
    entry_path = Path(entry_arg)
    entry_abs = entry_path if entry_path.is_absolute() else workspace / entry_path
    if not entry_abs.is_file():
        raise FileNotFoundError(entry_arg)

    profile_startup_flag = bool(profile_startup) or (
        os.environ.get("KEEL_PROFILE_STARTUP") == "1"
    )
    from .corelang.detect import detect_file

    detection = detect_file(entry_abs)
    core_check = detection.to_dict()
    if detection.ok and detection.source is not None:
        return _run_core1_script(
            entry_arg,
            entry_abs,
            detection.source,
            policy=policy,
            out_dir=out_dir,
            force_profile=force_profile,
            quiet=quiet,
            profile_startup_flag=profile_startup_flag,
        )

    code_hash = _record.sha256_file(entry_abs)
    cache_dir = optflow.cache_dir_for(workspace)
    hardware, platform_info = optflow.environment()
    t_plans0 = time.monotonic()
    aot_info: dict[str, Any] | None = None
    explicit_aot = aot_dir if aot_dir is not None else os.environ.get("KEEL_AOT_DIR")
    if explicit_aot:
        aot_raw: str | Path | None = explicit_aot
    elif no_aot:
        aot_raw = None
    else:
        aot_raw = _discover_aot_dir(workspace, entry_abs)
    aot_plans: list[dict[str, Any]] = []
    if aot_raw:
        try:
            from . import aot as _aot

            aot_plans, aot_info = _aot.load_plans(
                aot_raw,
                code_hash=code_hash,
                hardware=hardware,
                platform_info=platform_info,
            )
        except Exception as exc:  # AOT must never crash the run
            aot_plans = []
            aot_info = {
                "dir": str(aot_raw),
                "hit": False,
                "entries": 0,
                "reason": f"AOT load error: {type(exc).__name__}: {exc}",
                "rejected": [f"AOT load error: {type(exc).__name__}: {exc}"],
            }
    if aot_plans and aot_info and aot_info.get("hit"):
        warm_plans = aot_plans
    else:
        warm_plans = optflow.load_plans(cache_dir, code_hash, hardware, platform_info)
    if not observe_targets and warm_plans:
        derived_targets: list[str] = []
        for plan in warm_plans:
            if not isinstance(plan, dict) or plan.get("scope") != "library":
                continue
            target = plan.get("library_target") or plan.get("library_file")
            if isinstance(target, str) and target and target not in derived_targets:
                derived_targets.append(target)
        if derived_targets:
            observe_targets = derived_targets
    plans_lookup_ms = (time.monotonic() - t_plans0) * 1000.0

    out_path = Path(out_dir) if out_dir is not None else _record.default_out_dir()
    out_path.mkdir(parents=True, exist_ok=True)
    report_path = out_path / "report.md"
    records_path = out_path / "runs.jsonl"
    profile_dest = out_path / "profile.json"
    if profile_dest.exists():
        profile_dest.unlink()
    traces_dest = out_path / "bytecode_traces.json"
    if traces_dest.exists():
        traces_dest.unlink()

    tmp_dir = Path(tempfile.mkdtemp(prefix="keel-run-")).resolve()
    try:
        profile_path = tmp_dir / "profile.json"
        python_cmd = [sys.executable, "-B", "-m", "keel._bootstrap", entry_arg]
        t_sandbox0 = time.monotonic()
        sandbox_plan = build_sandbox(
            python_cmd,
            workspace=workspace,
            writable_dir=tmp_dir,
            allow_network=policy.network == "allow",
            allow_workspace_write=policy.workspace == "rw",
            read_paths=_sandbox_read_paths(
                policy,
                (
                    cache_dir,
                    (aot_info or {}).get("dir") if aot_info and aot_info.get("hit") else None,
                    entry_path.parent,
                    entry_path.parent.resolve(),
                ),
            ),
            write_paths=policy.write_paths,
            allow_subprocess=policy.subprocess == "allow",
        )
        sandbox_build_ms = (time.monotonic() - t_sandbox0) * 1000.0

        env = os.environ.copy()
        env["KEEL_PROFILE_OUT"] = str(profile_path)
        env["KEEL_TOP_N"] = str(policy.top_n)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if observe_targets:
            env["KEEL_OBSERVE_LIBS"] = json.dumps(observe_targets, ensure_ascii=False)
            if not warm_plans:
                env["KEEL_BC_TRACE"] = "1"
                env["KEEL_BC_TRACE_MAX"] = "32"
        env["TMPDIR"] = str(tmp_dir)
        env["TEMP"] = str(tmp_dir)
        env["TMP"] = str(tmp_dir)
        if warm_plans:
            opt_config_path = tmp_dir / "opt_config.json"
            optflow.write_child_config(opt_config_path, warm_plans)
            env["KEEL_OPT_CONFIG"] = str(opt_config_path)
            # M5-P1: a cached plan means we already know the hotspot; skip
            # cProfile so warm runs are as fast as possible. `keel build`
            # asks for force_profile to still report the remaining hotspots.
            if not force_profile:
                env["KEEL_PROFILE_SKIP"] = "1"
        else:
            # M6-S4: cold runs record one bounded bytecode trace per top-level
            # function so the bytecode JIT can specialize non-numpy hotspots.
            env["KEEL_BC_TRACE"] = "1"

        cpu_soft_seconds = (
            None if policy.cpu_ms is None else max(1, math.ceil(policy.cpu_ms / 1000.0))
        )
        started = time.monotonic()
        spawn_started = started
        try:
            proc = subprocess.Popen(
                list(sandbox_plan.argv),
                cwd=str(workspace),
                env=env,
                start_new_session=True,
                preexec_fn=None if cpu_soft_seconds is None else _make_cpu_limit(cpu_soft_seconds),
                stdout=subprocess.DEVNULL if quiet else None,
                stderr=subprocess.DEVNULL if quiet else None,
                pass_fds=sandbox_plan.pass_fds,
            )
        finally:
            sandbox_plan.close()
        try:
            returncode, rusage, reason, sampled_peak_mb = _wait_with_limits(
                proc, policy, started
            )
        except BaseException:
            _kill_group(proc.pid)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            raise
        wall_ms = (time.monotonic() - started) * 1000.0

        raw_profile: bytes | None = None
        if profile_path.is_file():
            try:
                raw_profile = profile_path.read_bytes()
            except OSError:
                raw_profile = None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    cpu_ms = (rusage.ru_utime + rusage.ru_stime) * 1000.0
    if reason == "cpu_limit" and policy.cpu_ms is not None and cpu_ms < policy.cpu_ms:
        # Wrapper rusage includes only bwrap/sandbox-exec, not the child whose
        # group CPU sample crossed the quota; report at least the quota.
        cpu_ms = float(policy.cpu_ms)

    # CPU limit shows up as SIGXCPU. If a script ignores SIGXCPU, RLIMIT_CPU's
    # hard limit kills it with SIGKILL one CPU-second later.
    term_sig = _terminated_by_signal(returncode)
    if reason is None and term_sig == int(signal.SIGXCPU):
        reason = "cpu_limit"
    elif (
        reason is None
        and policy.cpu_ms is not None
        and term_sig == int(signal.SIGKILL)
        and cpu_ms >= policy.cpu_ms
    ):
        reason = "cpu_limit"

    exit_info = _exit_info(returncode)
    status = exit_info.pop("_status")
    if reason == "cpu_limit":
        # Report the CPU-quota signal even when enforcement fell back from
        # SIGXCPU to SIGKILL (a process may ignore SIGXCPU; wrappers may not
        # forward it).  The quota classification is authoritative.
        exit_info["signal"] = int(signal.SIGXCPU)
        exit_info["code"] = 128 + int(signal.SIGXCPU)
        status = "cpu_limit"
    if reason is not None:
        exit_info["reason"] = reason
        exit_info["timeout"] = reason == "timeout"
        exit_info["cpu_limit"] = reason == "cpu_limit"
        exit_info["memory_limit"] = reason == "memory_limit"
        status = reason

    profile: dict[str, Any] = {"available": False, "total_ms": 0.0, "top": []}
    exception = None
    trace_digest = None
    payload_data: dict[str, Any] | None = None
    if raw_profile is not None:
        try:
            parsed = json.loads(raw_profile.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            payload_data = parsed
            payload_profile = parsed.get("profile")
            if isinstance(payload_profile, dict):
                profile = {
                    "available": bool(payload_profile.get("available", False)),
                    "skipped": bool(payload_profile.get("skipped", False)),
                    "total_ms": payload_profile.get("total_ms", 0.0),
                    "top": payload_profile.get("top", []),
                }
            if isinstance(parsed.get("exception"), dict):
                exception = parsed["exception"]
            profile_dest.write_bytes(raw_profile)
            trace_digest = _record.sha256_bytes(raw_profile)

    if payload_data is not None:
        bytecode_traces_payload = payload_data.get("bytecode_traces")
        if isinstance(bytecode_traces_payload, list) and bytecode_traces_payload:
            try:
                traces_dest.write_text(
                    json.dumps(bytecode_traces_payload, ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError:
                pass

    peak_mem_mb = max(_rusage_peak_mem_mb(rusage), sampled_peak_mb)
    artifacts = [str(report_path)]
    if profile_dest.exists():
        artifacts.append(str(profile_dest))
    if traces_dest.exists():
        artifacts.append(str(traces_dest))

    rec: dict[str, Any] = {
        "run_id": _record.new_run_id(),
        "created_at": _record.utc_now_iso(),
        "entry": entry_arg,
        "code_hash": code_hash,
        "policy_version": policy.version,
        "workspace": str(workspace),
        "backend": _record.backend_info(),
        "core_check": core_check,
        "sandbox": {
            "strength": sandbox_plan.strength,
            "kind": sandbox_plan.kind,
            "network": policy.network,
            "workspace": policy.workspace,
        },
        "quota": {
            "wall_ms": 0 if policy.wall_ms is None else policy.wall_ms,
            "cpu_ms": 0 if policy.cpu_ms is None else policy.cpu_ms,
            "mem_mb": policy.mem_mb,
        },
        "quota_used": {
            "wall_ms": round(wall_ms, 2),
            "cpu_ms": round(cpu_ms, 2),
            "peak_mem_mb": round(peak_mem_mb, 2),
        },
        "exit": exit_info,
        "status": status,
        "profile": profile,
        "hotspot_source": (
            "cached plan"
            if (warm_plans and status == "ok")
            else ("profile" if profile.get("available") else "none")
        ),
        "trace_digest": trace_digest,
        "exception": exception,
        "artifacts": artifacts,
        "warnings": [sandbox_plan.warn] if sandbox_plan.warn else [],
    }

    if isinstance(payload_data, dict) and isinstance(payload_data.get("library_observation"), dict):
        rec["library_observation"] = payload_data["library_observation"]

    bytecode_traces_for_advice: list[dict[str, Any]] | None = None
    compile_ms = 0.0
    if warm_plans and status == "ok":
        runtime_payload = (
            payload_data.get("optimization_runtime")
            if isinstance(payload_data, dict)
            else None
        )
        try:
            optimization = optflow.warm_optimization(
                warm_plans,
                runtime_payload if isinstance(runtime_payload, dict) else None,
                Path(str((aot_info or {}).get("dir"))) if (aot_info or {}).get("hit") else cache_dir,
            )
        except Exception as exc:  # optimization must never crash the run
            optimization = optflow.error_optimization(exc)
    elif status != "ok":
        optimization = optflow.skipped(rec)
    else:
        observation = (
            payload_data.get("observation")
            if isinstance(payload_data, dict)
            else None
        )
        try:
            bytecode_traces = (
                payload_data.get("bytecode_traces")
                if isinstance(payload_data, dict)
                else None
            )
            t_compile0 = time.monotonic()
            try:
                optimization = optflow.cold_optimization(
                    rec,
                    observation if isinstance(observation, dict) else None,
                    cache_dir,
                    hardware,
                    platform_info,
                    entry_abs,
                    bytecode_traces=bytecode_traces if isinstance(bytecode_traces, list) else None,
                )
            finally:
                compile_ms = (time.monotonic() - t_compile0) * 1000.0
            if isinstance(bytecode_traces, list):
                bytecode_traces_for_advice = bytecode_traces
        except Exception as exc:  # optimization must never crash the run
            optimization = optflow.error_optimization(exc)
    if bytecode_traces_for_advice is None and isinstance(payload_data, dict):
        payload_traces = payload_data.get("bytecode_traces")
        if isinstance(payload_traces, list) and payload_traces:
            bytecode_traces_for_advice = payload_traces
    rec["optimization"] = optimization

    # M5: human-readable advice (accelerated list + why not + how to fix).
    try:
        rec["advice"] = _advice.build_advice(
            rec, workspace=workspace, bytecode_traces=bytecode_traces_for_advice
        )
    except Exception as exc:  # advice must never crash the run
        rec["advice"] = {
            "schema": _advice.SCHEMA,
            "available": False,
            "accelerated": [],
            "not_accelerated": [],
            "error": f"{type(exc).__name__}: {exc}",
        }

    if aot_info is not None:
        rec["aot"] = aot_info

    if profile_startup_flag:
        child_timings = (
            payload_data.get("timings")
            if isinstance(payload_data, dict) and isinstance(payload_data.get("timings"), dict)
            else {}
        )
        child_started = child_timings.get("started_at")
        if isinstance(child_started, (int, float)):
            python_boot_ms = max(0.0, (float(child_started) - spawn_started) * 1000.0)
        else:
            python_boot_ms = max(0.0, wall_ms - float(child_timings.get("script_ms") or 0.0))
        startup_profile = {
            "schema": "keel.m7.startup.v1",
            "python_boot": round(python_boot_ms, 3),
            "import": round(float(child_timings.get("module_import_ms") or 0.0), 3),
            "sandbox": round(float(sandbox_build_ms), 3),
            "profile_or_cache": round(
                float(child_timings.get("prepare_ms") or 0.0) + float(plans_lookup_ms), 3
            ),
            "compile": round(float(compile_ms), 3),
            "script": round(float(child_timings.get("script_ms") or 0.0), 3),
            "total": round(float(wall_ms), 3),
            "warm_cache": bool(warm_plans),
            "aot_hit": bool((aot_info or {}).get("hit")),
            "profile_skipped": bool(child_timings.get("profile_skipped")),
        }
        rec["startup_profile"] = startup_profile
        try:
            startup_path = out_path / "startup_profile.json"
            startup_path.write_text(
                json.dumps(startup_profile, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    markdown = render_markdown(rec)
    report_path.write_text(markdown, encoding="utf-8")
    _record.append_jsonl(records_path, rec)
    summary = render_summary(rec, report_path=report_path, record_path=records_path)
    verbose_summary = render_summary(
        rec, report_path=report_path, record_path=records_path, verbose=True
    )
    return RunResult(
        record=rec,
        exit_code=exit_info["code"],
        report_markdown=markdown,
        summary=summary,
        verbose_summary=verbose_summary,
    )
