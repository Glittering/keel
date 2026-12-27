class Txn:
    amount: int
    account_age: int
    channel: int
    prior_flags: int


def score(t: Txn) -> int:
    s: int = 0
    if t.amount > 10000:
        s += 40
    elif t.amount > 3000:
        s += 20
    if t.account_age < 30:
        s += 25
    elif t.account_age < 180:
        s += 10
    if t.channel == 3:
        s += 20
    elif t.channel == 2:
        s += 8
    if t.prior_flags > 2:
        s += 30
    elif t.prior_flags > 0:
        s += 12
    return s


def main() -> int:
    n: int = input_int()
    state: int = input_int()
    reject: int = 0
    review: int = 0
    allow: int = 0
    total_score: int = 0
    for i in range(n):
        state = (state * 1103515245 + 12345) % 2147483648
        amount: int = state % 15000
        state = (state * 1103515245 + 12345) % 2147483648
        age: int = state % 500
        state = (state * 1103515245 + 12345) % 2147483648
        channel: int = state % 4
        state = (state * 1103515245 + 12345) % 2147483648
        flags: int = state % 5
        t: Txn = Txn(amount, age, channel, flags)
        s: int = score(t)
        total_score += s
        if s >= 65:
            reject += 1
        elif s >= 35:
            review += 1
        else:
            allow += 1
    print_int(reject)
    print_int(review)
    print_int(allow)
    print_int(total_score)
    return 0
