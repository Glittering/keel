def main() -> int:
    n: int = input_int()
    total: int = 0
    maxv: int = 0
    minv: int = 0
    above: int = 0
    for i in range(n):
        x: int = i * 13 + 17
        total += x
        if i == 0:
            maxv = x
            minv = x
        if x > maxv:
            maxv = x
        if x < minv:
            minv = x
        if x > 1500000:
            above += 1
    print_int(n)
    print_int(total)
    print_int(maxv)
    print_int(minv)
    print_int(above)
    return 0
