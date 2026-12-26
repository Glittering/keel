class Color:
    class Red:
        pass
    class Blue:
        pass


def pick(c: Color) -> int:
    code: int = 0
    match c:
        case Color.Red():
            code = 1
        case Color.Blue():
            code = 2
    return code


def main() -> int:
    return pick(Color.Blue())
