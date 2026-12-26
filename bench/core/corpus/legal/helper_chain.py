def double(x: int) -> int:
    return x * 2


def quad(x: int) -> int:
    return double(double(x))


def main() -> int:
    return quad(3)
