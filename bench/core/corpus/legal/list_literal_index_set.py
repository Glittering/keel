def main() -> int:
    xs: list[int] = [1, 2, 3]
    xs[1] = 7
    return xs[0] + xs[1] + xs[2]
