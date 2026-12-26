class Shape:
    pass


class Circle(Shape):
    def __init__(self, radius):
        self.radius = radius


class Rect(Shape):
    def __init__(self, width, height):
        self.width = width
        self.height = height


class Origin(Shape):
    pass


def area(s):
    if isinstance(s, Circle):
        return 3.0 * s.radius * s.radius
    if isinstance(s, Rect):
        return s.width * s.height
    return 0.0


def main():
    total = 0.0
    for i in range(1500000):
        m = i % 3
        s = Origin()
        if m == 0:
            s = Circle(1.5)
        elif m == 1:
            s = Rect(2.0, 3.0)
        total += area(s)
    print(total)
    return 0


main()
