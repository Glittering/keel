def f(xs: list[int]) -> list[int]:
    return xs


def main() -> int:
    a: list[int] = [1]
    b: list[int] = f(a)
    return b[0]
