"""Acceptance example for Keel (M1/M2): plain Python, no annotations, no contracts.

Run (after M1 exists):  keel run examples/hello_hotloop.py

Expected findings:
- M1 report: the hotspot is `dot` (the pure-Python elementwise loop).
- M2 report: `dot` is specialized into a native kernel with guards; fallback on
  non-float / ragged input still returns the correct Python result.

Note: inputs are built with cheap list repetition on purpose, so random-number
generation does not dominate the profile and hide the hot loop.
"""


def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y
    return total


def main():
    n = 200_000
    a = [1.5] * n
    b = [0.5] * n
    print(f"n={n}")
    s = dot(a, b)
    print(f"dot={s:.6f}")


if __name__ == "__main__":
    main()
