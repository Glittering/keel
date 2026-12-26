class Shape:
    class Circle:
        radius: float


def f(s: Shape) -> int:
    match s:
        case Shape.Nope():
            return 1
        case Shape.Circle(r):
            return 0


def main() -> int:
    return f(Shape.Circle(1.0))
