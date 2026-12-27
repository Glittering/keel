def main() -> int:
    n: int = input_int()
    xs: list[int] = input_int_array(n)
    total: int = 0
    maxv: int = 0
    minv: int = 0
    above: int = 0
    clamped: int = 0
    for i in range(n):
        x: int = xs[i]
        if x < 0:
            x = 0
            xs[i] = 0
            clamped += 1
        total += x
        if i == 0:
            maxv = x
            minv = x
        if x > maxv:
            maxv = x
        if x < minv:
            minv = x
        if x > 80:
            above += 1
    print_int(n)
    print_int(total)
    print_int(maxv)
    print_int(minv)
    print_int(above)
    print_int(clamped)
    print_int_array(xs)
    return 0
