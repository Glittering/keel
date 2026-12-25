"""M7 workload: batch business aggregation over list[dict] rows."""

N = 40000
CALLS = 500


def total_price(rows):
    total = 0.0
    for row in rows:
        total += row["price"] * row["qty"]
    return total


DATA = (
    [
        {"price": ((i * 17) % 500) / 10.0, "qty": float((i % 9) + 1)}
        for i in range(N)
    ],
)

if __name__ == "__main__":
    rows = DATA[0]
    total = 0.0
    for _ in range(CALLS):
        total += total_price(rows)
    print(f"RESULT {total:.1f}")
