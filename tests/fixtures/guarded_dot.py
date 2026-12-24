"""Test fixture: guarded dot with switchable input signatures.

First run with KEEL_TEST_CASE=normal (or unset) prepares the float64 cache
entry. Later runs can pass float32, a different length, non-contiguous views or
plain lists; the guard must reject them and fall back to Python.
"""

import os

import numpy as np


def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y
    return total


def main():
    case = os.environ.get("KEEL_TEST_CASE", "normal")
    n = 200_000
    if case == "normal":
        a = np.full(n, 1.5, dtype=np.float64)
        b = np.full(n, 0.5, dtype=np.float64)
    elif case == "dtype":
        a = np.full(n, 1.5, dtype=np.float32)
        b = np.full(n, 0.5, dtype=np.float32)
    elif case == "shape":
        n = 100_000
        a = np.full(n, 1.5, dtype=np.float64)
        b = np.full(n, 0.5, dtype=np.float64)
    elif case == "noncontiguous":
        base_a = np.empty(n * 2, dtype=np.float64)
        base_b = np.empty(n * 2, dtype=np.float64)
        base_a[::2] = 1.5
        base_b[::2] = 0.5
        a = base_a[::2]
        b = base_b[::2]
    elif case == "list":
        a = [1.5] * n
        b = [0.5] * n
    else:
        raise ValueError(f"unknown KEEL_TEST_CASE {case!r}")
    s = dot(a, b)
    print(f"dot={float(s):.6f}")


if __name__ == "__main__":
    main()
