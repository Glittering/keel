"""Python reference: deterministic transaction risk scoring stream."""
from __future__ import annotations

import sys


def score(amount: int, age: int, channel: int, flags: int) -> int:
    s = 0
    if amount > 10000:
        s += 40
    elif amount > 3000:
        s += 20
    if age < 30:
        s += 25
    elif age < 180:
        s += 10
    if channel == 3:
        s += 20
    elif channel == 2:
        s += 8
    if flags > 2:
        s += 30
    elif flags > 0:
        s += 12
    return s


def main() -> int:
    vals = [int(x) for x in sys.stdin.read().split()]
    n = vals[0]
    state = vals[1]
    reject = review = allow = total = 0
    for _ in range(n):
        state = (state * 1103515245 + 12345) % 2147483648
        amount = state % 15000
        state = (state * 1103515245 + 12345) % 2147483648
        age = state % 500
        state = (state * 1103515245 + 12345) % 2147483648
        channel = state % 4
        state = (state * 1103515245 + 12345) % 2147483648
        flags = state % 5
        s = score(amount, age, channel, flags)
        total += s
        if s >= 65:
            reject += 1
        elif s >= 35:
            review += 1
        else:
            allow += 1
    print(reject)
    print(review)
    print(allow)
    print(total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
