"""Python glue/reference: parse a numeric CSV column line and clean/aggregate it."""
from __future__ import annotations

import sys


def main() -> int:
    lines = sys.stdin.read().splitlines()
    n = int(lines[0].strip())
    xs = [int(x) for x in lines[1].split()]
    assert len(xs) == n
    total = maxv = minv = above = clamped = 0
    for i, v in enumerate(xs):
        if v < 0:
            v = 0
            xs[i] = 0
            clamped += 1
        total += v
        if i == 0:
            maxv = minv = v
        if v > maxv:
            maxv = v
        if v < minv:
            minv = v
        if v > 80:
            above += 1
    print(n)
    print(total)
    print(maxv)
    print(minv)
    print(above)
    print(clamped)
    print(" ".join(str(x) for x in xs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
