"""Python reference: stateful telemetry counter (bounded bucket + peak stats)."""
from __future__ import annotations

import sys


def main() -> int:
    n = int(sys.stdin.readline())
    total = 0
    state = 12345
    wraps = 0
    peak = 0
    for _ in range(n):
        state = state + 13
        if state > 1000000:
            state = state - 999983
            wraps += 1
        total += state
        if state > peak:
            peak = state
    print(n)
    print(total)
    print(wraps)
    print(peak)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
