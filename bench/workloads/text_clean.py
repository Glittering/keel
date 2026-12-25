"""M7 workload: text cleanup scoring over words (currently stays interpreted)."""

WORDS = 30000
CALLS = 100
PARTS = ("alpha", "beta", "gamma", "delta", "epsilon")


def word_score(text):
    total = 0.0
    for ch in text:
        if ch != " ":
            total += 1.0
    return total


DATA = (" ".join(PARTS[i % len(PARTS)] for i in range(WORDS)),)

if __name__ == "__main__":
    text = DATA[0]
    total = 0.0
    for _ in range(CALLS):
        total += word_score(text)
    print(f"RESULT {total:.1f}")
