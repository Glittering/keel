def main() -> int:
    s = 0
    for i in range(12000000):
        s = (s + i * 3) % 1000003
    print(s)
    return 0


main()
