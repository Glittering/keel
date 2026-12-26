class Shape:
    class Circle:
        radius: float
    class Rect:
        width: float
        height: float


def area(s: Shape) -> float:
    match s:
        case Shape.Circle(r):
            return 3.0 * r * r
        case Shape.Rect(w, h):
            return w * h


def main() -> float:
    return area(Shape.Circle(2.0))
