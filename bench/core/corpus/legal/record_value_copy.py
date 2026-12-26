class Pair:
    a: int
    b: int


def main() -> int:
    p: Pair = Pair(1, 2)
    q: Pair = p
    q.a = 9
    return p.a + q.a
