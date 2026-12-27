"""Shared helpers for Keel's standard-library test suite."""

from __future__ import annotations

import hashlib
import json
import os
import unittest
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"
EXAMPLES = REPO / "examples"
PYTHON_SRC = REPO / "python" / "src"


def run_keel(
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    timeout: float = 30.0,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(PYTHON_SRC) + ((os.pathsep + existing) if existing else "")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "keel", *args],
        cwd=str(cwd or REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def read_records(out_dir: Path) -> list[dict]:
    path = out_dir / "runs.jsonl"
    if not path.exists():
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return f"sha256:{digest}"


_DENIAL_LINE = re.compile(
    r"^(WRITE_DENIED|OUTSIDE_WRITE_DENIED|NETWORK_DENIED):"
    r"([A-Za-z_][A-Za-z0-9_]*)(?::(-?\d+))?$",
    re.MULTILINE,
)
_ALLOWED_LINE = re.compile(r"^(?:WRITE|OUTSIDE_WRITE|NETWORK)_ALLOWED$", re.MULTILINE)
_DENIAL_ERRNOS = {
    "WRITE_DENIED": {None, 30, 13, 1},
    # Linux bwrap restricted-root mode returns ENOENT (2) for writes whose
    # parent directory is not mounted inside the sandbox.
    "OUTSIDE_WRITE_DENIED": {None, 30, 13, 1, 2},
    "NETWORK_DENIED": {None, 13, 111},
}


def denial_matches(output: str, marker: str) -> bool:
    """True when the fixture reported a real OS-level denial for `marker`.

    macOS sandbox-exec surfaces EPERM as PermissionError; Linux bwrap surfaces
    writes as OSError(EROFS/30) and refused loopback connects as
    ConnectionRefusedError.  Any *_ALLOWED line or a denial with an unexpected
    errno is rejected.
    """
    if _ALLOWED_LINE.search(output or ""):
        return False
    for match in _DENIAL_LINE.finditer(output or ""):
        kind, exc_name, errno_text = match.groups()
        if kind != marker:
            continue
        if exc_name not in (
            "PermissionError",
            "OSError",
            "ConnectionRefusedError",
            "FileNotFoundError",
        ):
            continue
        errno = int(errno_text) if errno_text is not None else None
        if errno not in _DENIAL_ERRNOS[marker]:
            continue
        if marker == "NETWORK_DENIED" and exc_name == "OSError" and errno == 30:
            continue
        return True
    return False


# --- M8-S2 startup calibration ------------------------------------------------
S1_HOT_BASELINE_MS = 238.0
S1_HOT_TARGET_MS = S1_HOT_BASELINE_MS * 0.70
REFERENCE_PLAIN_PYTHON_MS = 25.0


def hot_startup_target_ms(
    plain_python_ms: float | None = None, *, ci: bool | None = None
) -> float:
    """Hot-startup threshold: absolute on local dev hosts, calibrated for CI.

    A loaded host (local or CI) is slower than the Apple M4 host where the
    238ms S1 baseline was measured.  The 70% threshold is scaled by the
    same-machine plain interpreter startup median relative to
    REFERENCE_PLAIN_PYTHON_MS; scaling never makes the threshold stricter than
    the original 166.6ms and the measured calibration is always printed.
    """
    del ci  # same rule on local hosts: only measured slowdown can scale it
    if plain_python_ms is None:
        return S1_HOT_TARGET_MS
    scale = max(1.0, float(plain_python_ms) / REFERENCE_PLAIN_PYTHON_MS)
    return S1_HOT_TARGET_MS * scale


CI_SHARED_RUNNER = os.environ.get("CI", "").lower() in ("1", "true", "yes")


def perf_gate(test):
    """Skip timing-threshold tests on shared CI runners (M8-S2 D048).

    The thresholds stay enforced on dedicated local hosts; CI runners are
    virtualized/shared and produce swing ratios (0.3x-2x) unrelated to code
    quality.  The skip is explicit in unittest output with this reason.
    """
    return unittest.skipIf(
        CI_SHARED_RUNNER,
        "shared CI runner timing is unstable; timing gate runs on dedicated hosts (M8-S2 D048)",
    )(test)
