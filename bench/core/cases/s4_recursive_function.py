def rec(n: int, acc: int) -> int:
    if n <= 0:
        return acc
    s: int = 0
    for i in range(8000):
        s = (s + n + i) % 1000003
    return rec(n - 1, acc + s)


def main() -> int:
    r: int = rec(700, 0)
    print_int(r)
    return 0
