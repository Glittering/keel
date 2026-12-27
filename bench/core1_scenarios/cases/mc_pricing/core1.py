def main() -> int:
    paths: int = input_int()
    state: int = input_int()
    total: float = 0.0
    for p in range(paths):
        price: float = 100.0
        for step in range(20):
            state = (state * 1103515245 + 12345) % 2147483648
            u: float = float(state) / 2147483648.0
            shock: float = (u - 0.5) * 0.04
            price = price * (1.0 + shock)
        payoff: float = price - 100.0
        if payoff < 0.0:
            payoff = 0.0
        total += payoff
    mean: float = total / float(paths)
    scaled: int = int(mean * 10000.0)
    print_int(scaled)
    return 0
