"""Run a plain Python script under the Keel sandbox and produce a RunRecord.

M1 scope: observe only. No source modification, no native acceleration, no
LLM/agent calls. Quota enforcement is added in the next slice.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import record as _record
from .policy import Policy
from .report import render_markdown, render_summary
from .sandbox import build_sandbox


@dataclass
class RunResult:
    record: dict[str, Any]
    exit_code: int
    report_markdown: str
    summary: str


def _wait_with_rusage(proc: subprocess.Popen) -> tuple[int, Any]:
    """Wait for proc without letting Popen reap it, so we get exact rusage."""
    while True:
        try:
            pid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
        except InterruptedError:
            continue
        if pid != 0:
            proc.returncode = os.waitstatus_to_exitcode(status)
            return proc.returncode, rusage
        time.sleep(0.005)


def _exit_info(returncode: int) -> dict[str, Any]:
    if returncode < 0:
        sig = -returncode
        code = 128 + sig
        signal: int | None = sig
    else:
        code = returncode
        signal = None
    if returncode == 0:
        status = "ok"
    elif signal is not None:
        status = "signaled"
    else:
        status = "error"
    return {
        "code": code,
        "signal": signal,
        "timeout": False,
        "cpu_limit": False,
        "memory_limit": False,
        "reason": None,
        "_status": status,
    }


def _peak_mem_mb(rusage: Any) -> float:
    if sys.platform == "darwin":
        return rusage.ru_maxrss / (1024.0 * 1024.0)
    return rusage.ru_maxrss / 1024.0


def run_script(
    entry: str | Path,
    *,
    policy: Policy | None = None,
    out_dir: str | Path | None = None,
) -> RunResult:
    policy = policy or Policy()
    entry_arg = str(entry)
    workspace = Path.cwd().resolve()
    entry_path = Path(entry_arg)
    entry_abs = entry_path if entry_path.is_absolute() else workspace / entry_path
    if not entry_abs.is_file():
        raise FileNotFoundError(entry_arg)

    out_path = Path(out_dir) if out_dir is not None else _record.default_out_dir()
    out_path.mkdir(parents=True, exist_ok=True)
    report_path = out_path / "report.md"
    records_path = out_path / "runs.jsonl"
    profile_dest = out_path / "profile.json"
    if profile_dest.exists():
        profile_dest.unlink()

    tmp_dir = Path(tempfile.mkdtemp(prefix="keel-run-")).resolve()
    try:
        profile_path = tmp_dir / "profile.json"
        python_cmd = [sys.executable, "-B", "-m", "keel._bootstrap", entry_arg]
        sandbox_plan = build_sandbox(
            python_cmd, workspace=workspace, writable_dir=tmp_dir
        )

        env = os.environ.copy()
        env["KEEL_PROFILE_OUT"] = str(profile_path)
        env["KEEL_TOP_N"] = str(policy.top_n)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = str(tmp_dir)
        env["TEMP"] = str(tmp_dir)
        env["TMP"] = str(tmp_dir)

        started = time.monotonic()
        proc = subprocess.Popen(
            list(sandbox_plan.argv),
            cwd=str(workspace),
            env=env,
            start_new_session=True,
        )
        returncode, rusage = _wait_with_rusage(proc)
        wall_ms = (time.monotonic() - started) * 1000.0

        raw_profile: bytes | None = None
        if profile_path.is_file():
            try:
                raw_profile = profile_path.read_bytes()
            except OSError:
                raw_profile = None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    profile: dict[str, Any] = {"available": False, "total_ms": 0.0, "top": []}
    exception = None
    trace_digest = None
    if raw_profile is not None:
        try:
            payload = json.loads(raw_profile.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            payload_profile = payload.get("profile")
            if isinstance(payload_profile, dict):
                profile = {
                    "available": True,
                    "total_ms": payload_profile.get("total_ms", 0.0),
                    "top": payload_profile.get("top", []),
                }
            if isinstance(payload.get("exception"), dict):
                exception = payload["exception"]
            profile_dest.write_bytes(raw_profile)
            trace_digest = _record.sha256_bytes(raw_profile)

    exit_info = _exit_info(returncode)
    status = exit_info.pop("_status")
    cpu_ms = (rusage.ru_utime + rusage.ru_stime) * 1000.0
    artifacts = [str(report_path)]
    if profile_dest.exists():
        artifacts.append(str(profile_dest))

    rec: dict[str, Any] = {
        "run_id": _record.new_run_id(),
        "created_at": _record.utc_now_iso(),
        "entry": entry_arg,
        "code_hash": _record.sha256_file(entry_abs),
        "policy_version": policy.version,
        "workspace": str(workspace),
        "backend": _record.backend_info(),
        "sandbox": {
            "strength": sandbox_plan.strength,
            "kind": sandbox_plan.kind,
            "network": policy.network,
            "workspace": policy.workspace,
        },
        "quota": {
            "wall_ms": policy.wall_ms,
            "cpu_ms": policy.cpu_ms,
            "mem_mb": policy.mem_mb,
        },
        "quota_used": {
            "wall_ms": round(wall_ms, 2),
            "cpu_ms": round(cpu_ms, 2),
            "peak_mem_mb": round(_peak_mem_mb(rusage), 2),
        },
        "exit": exit_info,
        "status": status,
        "profile": profile,
        "trace_digest": trace_digest,
        "exception": exception,
        "artifacts": artifacts,
        "warnings": [sandbox_plan.warn] if sandbox_plan.warn else [],
    }

    markdown = render_markdown(rec)
    report_path.write_text(markdown, encoding="utf-8")
    _record.append_jsonl(records_path, rec)
    summary = render_summary(rec, report_path=report_path, record_path=records_path)
    return RunResult(
        record=rec,
        exit_code=exit_info["code"],
        report_markdown=markdown,
        summary=summary,
    )
