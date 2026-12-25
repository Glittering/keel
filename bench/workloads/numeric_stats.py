"""M7 workload: batch numeric statistics over a float list (compiled hot loop)."""

N = 500000
CALLS = 150


def sum_list(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


DATA = ([((i * 37) % 1000) / 10.0 - 50.0 for i in range(N)],)

if __name__ == "__main__":
    xs = DATA[0]
    total = 0.0
    for _ in range(CALLS):
        total += sum_list(xs)
    print(f"RESULT {total:.1f}")
