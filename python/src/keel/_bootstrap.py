"""Child-side bootstrap: run a plain Python script under cProfile and write results.

This module runs inside the sandboxed child interpreter. It never calls an LLM
and never modifies user code. It writes a JSON profile/exception file so the
parent runtime can build a RunRecord even when the script exits nonzero.
"""

from __future__ import annotations

import cProfile
import json
import os
import pstats
import runpy
import sys
import traceback
from pathlib import Path

_BOOTSTRAP_FILE = os.path.abspath(__file__)


def _hotspots(profiler: cProfile.Profile, top_n: int) -> tuple[float, list[dict]]:
    stats = pstats.Stats(profiler)
    rows: list[dict] = []
    for (filename, lineno, func), (cc, nc, tt, ct, _callers) in stats.stats.items():
        # Never report the profiler bootstrap's own frames as user hotspots.
        if filename and not filename.startswith("<") and os.path.abspath(filename) == _BOOTSTRAP_FILE:
            continue
        if tt <= 0:
            continue
        rows.append(
            {
                "func": func,
                "file": filename,
                "line": int(lineno),
                "calls": int(nc),
                "self_ms": round(tt * 1000.0, 3),
                "cum_ms": round(ct * 1000.0, 3),
                "_self_s": tt,
            }
        )
    total_self_s = sum(row["_self_s"] for row in rows)
    for row in rows:
        row["share"] = (
            round(row["_self_s"] / total_self_s, 4) if total_self_s > 0 else 0.0
        )
        del row["_self_s"]
    rows.sort(key=lambda row: (-row["self_ms"], row["func"], row["file"]))
    return round(total_self_s * 1000.0, 3), rows[:top_n]


def _write_profile(path: str | None, payload: dict) -> None:
    if not path:
        return
    try:
        Path(path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        # Profiling output is best-effort; never turn it into a script failure.
        pass


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("keel bootstrap: missing script path", file=sys.stderr)
        return 2
    script = args[0]
    profile_out = os.environ.get("KEEL_PROFILE_OUT")
    try:
        top_n = max(1, int(os.environ.get("KEEL_TOP_N", "5")))
    except ValueError:
        top_n = 5

    script_dir = os.path.dirname(os.path.abspath(script))
    if script_dir:
        sys.path.insert(0, script_dir)
    sys.argv = [script, *args[1:]]

    profiler = cProfile.Profile()
    exit_code = 0
    exception = None

    profiler.enable()
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if code is None:
            exit_code = 0
        elif isinstance(code, int):
            exit_code = code
        else:
            print(code, file=sys.stderr)
            exit_code = 1
    except BaseException as exc:  # noqa: BLE001 - bootstrap must report every failure
        exit_code = 1
        trace = traceback.format_exc()
        print(trace, file=sys.stderr, end="" if trace.endswith("\n") else "\n")
        exception = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": trace,
        }
    finally:
        profiler.disable()

    total_ms, top = _hotspots(profiler, top_n)
    payload = {
        "script": script,
        "exit_code": exit_code,
        "exception": exception,
        "profile": {
            "available": True,
            "total_ms": total_ms,
            "top": top,
        },
    }
    _write_profile(profile_out, payload)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
