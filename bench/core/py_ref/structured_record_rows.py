class Row:
    __slots__ = ("key", "value", "active")
    def __init__(self, key, value, active):
        self.key = key
        self.value = value
        self.active = active


def score(r):
    if r.active:
        return r.key * 3 + r.value
    return r.value - r.key


def main():
    total = 0
    for i in range(3000000):
        r = Row(i, (i * 7) % 13, (i % 3) != 0)
        if r.key % 2 == 0:
            total = (total + score(r) + r.value) % 1000003
        else:
            total = (total + r.value - r.key) % 1000003
    print(total)
    return 0


main()
