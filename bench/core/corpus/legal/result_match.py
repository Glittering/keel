def parse(x: int) -> Result[int, int]:
    if x >= 0:
        return Ok(x)
    return Err(-x)


def handle(r: Result[int, int]) -> int:
    match r:
        case Ok(v):
            return v
        case Err(e):
            return e


def main() -> int:
    return handle(parse(5))
