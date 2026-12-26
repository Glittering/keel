class Point:
    x: int
    y: int


def main() -> int:
    p: Point = Point(3, 4)
    return p.x + p.y
