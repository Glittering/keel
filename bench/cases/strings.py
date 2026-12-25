"""Benchmark case: string scan (expected to stay interpreted by design)."""

WORDS = 30000
PARTS = ("alpha", "beta", "gamma", "delta", "epsilon")


def word_score(text):
    total = 0.0
    for ch in text:
        if ch != " ":
            total += 1.0
    return total


DATA = (" ".join(PARTS[i % len(PARTS)] for i in range(WORDS)),)

if __name__ == "__main__":
    print(f"{word_score(*DATA):.6f}")
