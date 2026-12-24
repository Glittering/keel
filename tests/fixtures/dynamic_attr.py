"""Test fixture: dynamic attribute access in a hot loop (must stay interpreted)."""


class Box:
    def __init__(self, value):
        self.value = value


def total(items):
    acc = 0.0
    for item in items:
        acc += item.value * 2.0
    return acc


def main():
    items = [Box(1.5)] * 200_000
    print(f"total={total(items):.6f}")


if __name__ == "__main__":
    main()
