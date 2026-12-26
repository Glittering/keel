class Counter:
    n: int


def bump(c: Counter) -> int:
    c.n += 2
    return c.n


def main() -> int:
    c: Counter = Counter(1)
    return bump(c) + c.n
