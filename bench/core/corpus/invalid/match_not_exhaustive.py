class Shape:
    class Circle:
        radius: float
    class Rect:
        width: float
        height: float


def f(s: Shape) -> int:
    match s:
        case Shape.Circle(r):
            return 1
    return 0


def main() -> int:
    return f(Shape.Circle(1.0))
