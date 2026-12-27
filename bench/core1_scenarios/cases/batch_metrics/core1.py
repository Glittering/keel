def main() -> int:
    n: int = input_int()
    total: int = 0
    state: int = 12345
    wraps: int = 0
    peak: int = 0
    for i in range(n):
        state = state + 13
        if state > 1000000:
            state = state - 999983
            wraps += 1
        total += state
        if state > peak:
            peak = state
    print_int(n)
    print_int(total)
    print_int(wraps)
    print_int(peak)
    return 0
