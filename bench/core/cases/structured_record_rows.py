class Row:
    key: int
    value: int
    active: bool


def score(r: Row) -> int:
    if r.active:
        return r.key * 3 + r.value
    return r.value - r.key


def main() -> int:
    total: int = 0
    for i in range(3000000):
        r: Row = Row(i, (i * 7) % 13, (i % 3) != 0)
        if r.key % 2 == 0:
            total = (total + score(r) + r.value) % 1000003
        else:
            total = (total + r.value - r.key) % 1000003
    print_int(total)
    return 0
