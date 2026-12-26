class Shape:
    class Circle:
        radius: float
    class Origin:
        pass


def f(s: Shape) -> int:
    match s:
        case Shape.Circle(r):
            return 1
        case Shape.Circle(r):
            return 2
        case Shape.Origin():
            return 0


def main() -> int:
    return f(Shape.Origin())
