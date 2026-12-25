"""Benchmark case: pure numeric float-list sum (compiled by the bytecode JIT)."""

N = 60000


def sum_list(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


DATA = ([((i * 37) % 1000) / 10.0 - 50.0 for i in range(N)],)

if __name__ == "__main__":
    print(f"{sum_list(*DATA):.6f}")
