#include <inttypes.h>
#include <stdio.h>
#include <stdint.h>

int main(void) {
    int64_t paths = 0, state = 0;
    if (scanf("%" SCNd64 "%" SCNd64, &paths, &state) != 2) return 2;
    double total = 0.0;
    for (int64_t p = 0; p < paths; p++) {
        double price = 100.0;
        for (int step = 0; step < 20; step++) {
            state = (state * 1103515245 + 12345) % 2147483648LL;
            double u = (double)state / 2147483648.0;
            double shock = (u - 0.5) * 0.04;
            price = price * (1.0 + shock);
        }
        double payoff = price - 100.0;
        if (payoff < 0.0) payoff = 0.0;
        total += payoff;
    }
    double mean = total / (double)paths;
    int64_t scaled = (int64_t)(mean * 10000.0);
    printf("%" PRId64 "\n", scaled);
    return 0;
}
