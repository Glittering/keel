#!/usr/bin/env python3
"""M13 pure-Host project template (stdlib only).

Start here: keep the full application in Python Host first. Add a Core-1
kernel only for a measured pure-compute hotspot, then run the full tests again.
"""

from __future__ import annotations

import argparse
import json


def sum_squares(count: int) -> int:
    total = 0
    for value in range(1, count + 1):
        total += value * value
    return total


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keel M13 Host template")
    parser.add_argument("--count", type=int, default=5, help="number of terms")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    print(json.dumps({"count": args.count, "sum_squares": sum_squares(args.count)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
