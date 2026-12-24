"""Test fixture: dot on a one-element array; native overhead should exceed gain."""

import numpy as np


def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y
    return total


def main():
    a = np.full(1, 1.5, dtype=np.float64)
    b = np.full(1, 0.5, dtype=np.float64)
    s = dot(a, b)
    print(f"dot={float(s):.6f}")


if __name__ == "__main__":
    main()
