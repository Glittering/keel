def main() -> int:
    fs: list[float] = [1.0, 2.0]
    bs: list[bool] = [True, False]
    if bs[0]:
        return len(fs)
    return 0
