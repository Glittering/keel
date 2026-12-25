"""M8 workload: conditional filter + aggregation over list[dict] rows (S5 target)."""

N = 40000
CALLS = 700


def filtered_total(rows):
    total = 0.0
    for row in rows:
        if row["qty"] >= 3:
            total += row["price"] * row["qty"]
    return total


DATA = (
    [
        {
            "price": ((i * 17) % 500) / 10.0,
            "qty": float((i % 7) + 1),
        }
        for i in range(N)
    ],
)

if __name__ == "__main__":
    rows = DATA[0]
    total = 0.0
    for _ in range(CALLS):
        total += filtered_total(rows)
    print(f"RESULT {total:.1f}")
