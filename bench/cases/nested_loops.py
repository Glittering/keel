"""Benchmark case: nested loops over two float lists."""

M = 400
N = 400


def nested_sum(xs, ys):
    total = 0.0
    for x in xs:
        for y in ys:
            total += x * y
    return total


DATA = (
    [((i * 13) % 100) / 8.0 - 6.0 for i in range(M)],
    [((i * 29) % 100) / 8.0 - 6.0 for i in range(N)],
)

if __name__ == "__main__":
    print(f"{nested_sum(*DATA):.6f}")
