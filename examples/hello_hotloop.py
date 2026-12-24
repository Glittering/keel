"""Acceptance example for Keel (M1/M2): plain Python, no annotations, no contracts.

Run (after M1 exists):  keel run examples/hello_hotloop.py

Expected findings:
- M1 report: the hotspot is `dot` (the pure-Python elementwise loop).
- M2 report: `dot` is specialized into a native kernel with guards; fallback on
  non-float / ragged input still returns the correct Python result.
"""

import random
import time


def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y
    return total


def make_vec(n, seed):
    rng = random.Random(seed)
    return [rng.random() for _ in range(n)]


def main():
    n = 200_000
    a = make_vec(n, 1)
    b = make_vec(n, 2)
    print(f"n={n}")
    t0 = time.perf_counter()
    s = dot(a, b)
    t1 = time.perf_counter()
    print(f"dot={s:.6f}")
    print(f"dot_seconds={t1 - t0:.6f}")


if __name__ == "__main__":
    main()
