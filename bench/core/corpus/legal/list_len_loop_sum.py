def sum_list(xs: list[int]) -> int:
    total: int = 0
    for i in range(len(xs)):
        total += xs[i]
    return total


def main() -> int:
    ys: list[int] = [1, 2, 3, 4]
    return sum_list(ys)
