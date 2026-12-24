"""Keel CLI: `keel run <script.py>` (M1: sandbox + observe + record/report)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .policy import Policy
from .runner import run_script

STAGE = "M2 (adaptive native acceleration) — complete; next: M3"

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
    print("run: `keel run <script.py> [--out DIR]`")
    return 0


def cmd_plan(_: argparse.Namespace) -> int:
    plan = _docs_dir() / "PLAN.md"
    if not plan.exists():
        print(f"plan not found: {plan}", file=sys.stderr)
        return 1
    print(plan.read_text(encoding="utf-8"))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    try:
        policy = Policy().with_quota(
            wall_ms=args.wall_ms,
            cpu_ms=args.cpu_ms,
            mem_mb=args.mem_mb,
        )
    except ValueError as exc:
        print(f"keel run: invalid policy: {exc}", file=sys.stderr)
        return 2
    try:
        result = run_script(args.script, policy=policy, out_dir=args.out)
    except FileNotFoundError:
        print(f"keel run: file not found: {args.script}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"keel run: {exc}", file=sys.stderr)
        return 2
    sys.stdout.flush()
    print(result.summary)
    sys.stdout.flush()
    return result.exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="keel", description="Keel runtime CLI")
    parser.add_argument("--version", action="version", version=f"keel {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="show current stage and documentation")
    p_status.set_defaults(func=cmd_status)

    p_plan = sub.add_parser("plan", help="print the current plan")
    p_plan.set_defaults(func=cmd_plan)

    p_run = sub.add_parser(
        "run",
        help="run a Python script in the sandbox with default policy and write a report",
    )
    p_run.add_argument("script", help="Python entry script")
    p_run.add_argument("--out", help="directory for runs.jsonl, report.md and profile.json")
    p_run.add_argument(
        "--wall-ms",
        type=int,
        default=None,
        help="admin/platform wall-clock quota override in ms (default 30000)",
    )
    p_run.add_argument(
        "--cpu-ms",
        type=int,
        default=None,
        help="admin/platform CPU quota override in ms (default 10000)",
    )
    p_run.add_argument(
        "--mem-mb",
        type=int,
        default=None,
        help="admin/platform memory quota override in MB (default 512)",
    )
    p_run.set_defaults(func=cmd_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
