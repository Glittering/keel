"""Python reference: deterministic telemetry event-sequence metrics."""
from __future__ import annotations

import sys


def main() -> int:
    lines = sys.stdin.read().split()
    n = int(lines[0])
    total = 0
    maxv = 0
    minv = 0
    above = 0
    for i in range(n):
        x = i * 13 + 17
        total += x
        if i == 0:
            maxv = x
            minv = x
        if x > maxv:
            maxv = x
        if x < minv:
            minv = x
        if x > 1500000:
            above += 1
    print(n)
    print(total)
    print(maxv)
    print(minv)
    print(above)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
