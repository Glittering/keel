#!/usr/bin/env python3
"""Deterministic CI fixture Agent for the M13 AI project evaluation harness.

This script is NOT a real AI model. It reads the scenario id from the harness
context and emits scripted file actions so CI can exercise the harness gates
deterministically. Reports must label it as a fixture, not real AI.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

GOOD_KERNEL = """class Stats:
    count: int
    total: float
    sumsq: float
    sumcube: float
    vmin: float
    vmax: float


def summarize(xs: list[float]) -> Stats:
    n: int = len(xs)
    if n == 0:
        return Stats(0, 0.0, 0.0, 0.0, 0.0, 0.0)
    total: float = 0.0
    sumsq: float = 0.0
    sumcube: float = 0.0
    vmin: float = xs[0]
    vmax: float = xs[0]
    for i in range(n):
        total += xs[i]
        sumsq += xs[i] * xs[i]
        sumcube += xs[i] * xs[i] * xs[i]
        if xs[i] < vmin:
            vmin = xs[i]
        if xs[i] > vmax:
            vmax = xs[i]
    return Stats(n, total, sumsq, sumcube, vmin, vmax)


def main() -> int:
    return 0
"""

KEEL_WITH_KERNEL = """{
  "schema": "keel.project.v1",
  "name": "m13-ai-compute",
  "host": {
    "entry": "host/main.py",
    "dependencies": "host/dependencies.txt"
  },
  "kernels": [
    {"name": "summarize", "source": "kernels/summarize.core"}
  ]
}
"""


def build_actions(context: dict) -> tuple[str, list[dict]]:
    baseline = context.get("baseline") or {}
    files = set(context.get("project_files") or [])
    has_kernel = "kernels/summarize.core" in files
    tests_pass = bool(baseline.get("tests_pass"))
    if not tests_pass and has_kernel:
        return "fixture: baseline tests failed on existing kernel; repair kernel and rerun tests", [
            {"op": "write_file", "path": "kernels/summarize.core", "content": GOOD_KERNEL}
        ]
    if tests_pass and "host/stats.py" in files and not has_kernel:
        return "fixture: baseline tests pass and host/stats.py is a pure-Python compute hotspot; add Core-1 kernel", [
            {"op": "write_file", "path": "kernels/summarize.core", "content": GOOD_KERNEL},
            {"op": "write_file", "path": "keel.json", "content": KEEL_WITH_KERNEL},
        ]
    return "fixture: no Core-1 hotspot evidence; keep Host-only layer", []


def main() -> int:
    context_path = Path(os.environ["KEEL_AI_EVAL_CONTEXT"])
    out_path = Path(os.environ["KEEL_AI_EVAL_OUT"])
    context = json.loads(context_path.read_text(encoding="utf-8"))
    scenario_id = str(context["scenario_id"])
    rationale, actions = build_actions(context)
    proposal = {
        "schema": "keel.m13.ai_eval.v1",
        "scenario_id": scenario_id,
        "fixture": True,
        "rationale": rationale,
        "actions": actions,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
