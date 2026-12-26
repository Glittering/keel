def main() -> int:
    total: int = 0
    for i in range(10):
        if i == 3:
            continue
        if i == 8:
            break
        total += i
    return total
