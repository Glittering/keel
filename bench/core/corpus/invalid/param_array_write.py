def f(xs: list[int]) -> int:
    xs[0] = 1
    return 0


def main() -> int:
    a: list[int] = [1]
    return f(a)
