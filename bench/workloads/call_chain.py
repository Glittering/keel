"""M8 workload: hot loop calling pure-Python leaf helpers (S4 inlining target)."""

CALLS = 170


def scale(x):
    return x * 1.5 + 0.25


def bias(x):
    return x - 3.0


def call_chain(xs):
    total = 0.0
    for x in xs:
        total += bias(scale(x))
    return total


DATA = ([((i * 37) % 1000) / 10.0 - 50.0 for i in range(40000)],)

if __name__ == "__main__":
    xs = DATA[0]
    total = 0.0
    for _ in range(CALLS):
        total += call_chain(xs)
    print(f"RESULT {total:.1f}")
