"""M5-P1 demo: run `keel build` on this file to see one accelerated hotspot
and two "not accelerated" hotspots with reasons and suggested rewrites.

- dot_index:        index loop over two float64 numpy arrays  -> compiled
- dot_int:          int accumulator (`total = 0`) with floats  -> near miss
- total_price:      dict field access in a loop                -> vectorize with numpy
"""

import numpy as np


def dot_index(a, b):
    total = 0.0
    for i in range(len(a)):
        total += a[i] * b[i]
    return total


def dot_int(a, b):
    total = 0
    for x, y in zip(a, b):
        total += x * y
    return total


def total_price(rows):
    total = 0.0
    for r in rows:
        total += r["price"] * r["qty"]
    return total


def main():
    n = 400_000
    a = np.full(n, 1.5, dtype=np.float64)
    b = np.full(n, 0.5, dtype=np.float64)
    print(f"dot_index={dot_index(a, b):.6f}")
    # Near-miss demo intentionally uses smaller arrays so noisy profiling can
    # never make it outrank the compilable dot_index hotspot.
    m = 60_000
    c = np.full(m, 1.5, dtype=np.float64)
    d = np.full(m, 0.5, dtype=np.float64)
    print(f"dot_int={float(dot_int(c, d)):.6f}")
    rows = [{"price": 3.5, "qty": 2}] * 100_000
    print(f"total_price={total_price(rows):.6f}")


if __name__ == "__main__":
    main()