def main() -> int:
    s: int = 0
    for i in range(12000000):
        s = (s + i * 3) % 1000003
    print_int(s)
    return 0
