#include <inttypes.h>
#include <stdio.h>
#include <stdint.h>

typedef struct {
    int64_t amount;
    int64_t age;
    int64_t channel;
    int64_t flags;
} Txn;

static int64_t score(Txn t) {
    int64_t s = 0;
    if (t.amount > 10000) s += 40;
    else if (t.amount > 3000) s += 20;
    if (t.age < 30) s += 25;
    else if (t.age < 180) s += 10;
    if (t.channel == 3) s += 20;
    else if (t.channel == 2) s += 8;
    if (t.flags > 2) s += 30;
    else if (t.flags > 0) s += 12;
    return s;
}

int main(void) {
    int64_t n = 0, state = 0;
    if (scanf("%" SCNd64 "%" SCNd64, &n, &state) != 2) return 2;
    int64_t reject = 0, review = 0, allow = 0, total = 0;
    for (int64_t i = 0; i < n; i++) {
        state = (state * 1103515245LL + 12345LL) % 2147483648LL;
        int64_t amount = state % 15000;
        state = (state * 1103515245LL + 12345LL) % 2147483648LL;
        int64_t age = state % 500;
        state = (state * 1103515245LL + 12345LL) % 2147483648LL;
        int64_t channel = state % 4;
        state = (state * 1103515245LL + 12345LL) % 2147483648LL;
        int64_t flags = state % 5;
        Txn t = {amount, age, channel, flags};
        int64_t s = score(t);
        total += s;
        if (s >= 65) reject++;
        else if (s >= 35) review++;
        else allow++;
    }
    printf("%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n", reject, review, allow, total);
    return 0;
}
