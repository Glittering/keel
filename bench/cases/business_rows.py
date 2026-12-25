"""Benchmark case: list[dict] business rows (columnar shadow layout)."""

N = 40000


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
    print(f"{total_price(*DATA):.6f}")
