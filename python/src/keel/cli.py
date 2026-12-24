"""Keel CLI skeleton (M0).

Only `status` and `plan` work. `run` is reserved for M1 and currently reports
that the runtime is not implemented yet, so the skeleton never pretends to work.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__

STAGE = "M0 (planning & skeleton)"

DOCS = ["VISION.md", "ARCHITECTURE.md", "PLAN.md", "DECISIONS.md"]


def _repo_root() -> Path:
    # python/src/keel/cli.py -> repo root is 3 levels up from this file
    return Path(__file__).resolve().parents[3]


def _docs_dir() -> Path:
    return _repo_root() / "docs"


def cmd_status(_: argparse.Namespace) -> int:
    docs = _docs_dir()
    print(f"keel {__version__}")
    print(f"stage: {STAGE}")
    print(f"docs:  {docs}")
    for name in DOCS:
        path = docs / name
        print(f"  [{'x' if path.exists() else ' '}] {name}")
    print()
    print("runtime: not implemented yet (M1). `keel run` will only print a notice.")
    return 0


def cmd_plan(_: argparse.Namespace) -> int:
    plan = _docs_dir() / "PLAN.md"
    if not plan.exists():
        print(f"plan not found: {plan}", file=sys.stderr)
        return 1
    print(plan.read_text(encoding="utf-8"))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    target = Path(args.script)
    if not target.exists():
        print(f"keel run: file not found: {target}", file=sys.stderr)
        return 2
    print("keel run is not implemented yet (M1: sandbox + quota + profile report).", file=sys.stderr)
    print(f"requested: {target}", file=sys.stderr)
    print("see docs/PLAN.md#m1 for what this command will do.", file=sys.stderr)
    return 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="keel", description="Keel runtime CLI (M0 skeleton)")
    parser.add_argument("--version", action="version", version=f"keel {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="show current stage and documentation")
    p_status.set_defaults(func=cmd_status)

    p_plan = sub.add_parser("plan", help="print the current plan")
    p_plan.set_defaults(func=cmd_plan)

    p_run = sub.add_parser("run", help="(M1) run a Python script in the sandbox with quota and profile report")
    p_run.add_argument("script", help="Python entry script")
    p_run.add_argument("--out", help="directory for run record and report (M1)")
    p_run.set_defaults(func=cmd_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
