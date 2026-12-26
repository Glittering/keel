class Inner:
    a: int


class Outer:
    inner: Inner
    flag: bool


def main() -> int:
    o: Outer = Outer(Inner(5), True)
    return o.inner.a
