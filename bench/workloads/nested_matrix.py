"""M7 workload: nested-loop matrix-like reduction over two float lists."""

M = 400
N = 400
CALLS = 240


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
    xs, ys = DATA
    total = 0.0
    for _ in range(CALLS):
        total += nested_sum(xs, ys)
    print(f"RESULT {total:.1f}")
