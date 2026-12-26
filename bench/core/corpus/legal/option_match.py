def maybe(x: int) -> Option[int]:
    if x > 0:
        return Some(x)
    return Nothing()


def value(o: Option[int]) -> int:
    match o:
        case Some(v):
            return v
        case Nothing():
            return -1


def main() -> int:
    return value(maybe(7))
