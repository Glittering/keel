def main() -> int:
    def inner(x: int) -> int:
        return x + 1
    return inner(1)
