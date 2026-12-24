"""Acceptance example for Keel (M1/M2): plain Python, no annotations, no contracts.

Run:  keel run examples/hello_hotloop.py

Expected findings:
- M1 report: the hotspot is `dot` (the pure-Python elementwise loop).
- M2 report: `dot` is specialized into a native kernel with guards; fallback on
  different dtype / shape / non-contiguous input still returns the correct
  Python result.

Inputs are contiguous numpy float64 arrays: Python lists cannot be passed to a
native numeric kernel without a conversion that already costs more than the
pure-Python loop (see findings.md F007 / D015).
"""

import numpy as np


def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y
    return total


def main():
    n = 200_000
    a = np.full(n, 1.5, dtype=np.float64)
    b = np.full(n, 0.5, dtype=np.float64)
    print(f"n={n}")
    s = dot(a, b)
    print(f"dot={s:.6f}")


if __name__ == "__main__":
    main()
