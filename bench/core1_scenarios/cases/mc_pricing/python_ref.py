"""Python reference: deterministic Monte Carlo option-pricing simulation."""
from __future__ import annotations

import sys


def main() -> int:
    lines = sys.stdin.read().split()
    paths = int(lines[0])
    state = int(lines[1])
    total = 0.0
    for _ in range(paths):
        price = 100.0
        for _step in range(20):
            state = (state * 1103515245 + 12345) % 2147483648
            u = float(state) / 2147483648.0
            shock = (u - 0.5) * 0.04
            price = price * (1.0 + shock)
        payoff = price - 100.0
        if payoff < 0.0:
            payoff = 0.0
        total += payoff
    mean = total / float(paths)
    print(int(mean * 10000.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
