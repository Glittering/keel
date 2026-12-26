class Shape:
    class Circle:
        radius: float
    class Rect:
        width: float
        height: float
    class Origin:
        pass


def area(s: Shape) -> float:
    match s:
        case Shape.Circle(r):
            return 3.0 * r * r
        case Shape.Rect(w, h):
            return w * h
        case Shape.Origin():
            return 0.0


def main() -> int:
    total: float = 0.0
    for i in range(1500000):
        m: int = i % 3
        s: Shape = Shape.Origin()
        if m == 0:
            s = Shape.Circle(1.5)
        elif m == 1:
            s = Shape.Rect(2.0, 3.0)
        total += area(s)
    print_float(total)
    return 0
