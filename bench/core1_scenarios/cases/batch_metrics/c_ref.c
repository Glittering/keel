#include <inttypes.h>
#include <stdio.h>
#include <stdint.h>

int main(void) {
    int64_t n = 0;
    if (scanf("%" SCNd64, &n) != 1) return 2;
    int64_t total = 0, state = 12345, wraps = 0, peak = 0;
    for (int64_t i = 0; i < n; i++) {
        state = state + 13;
        if (state > 1000000) {
            state = state - 999983;
            wraps++;
        }
        total += state;
        if (state > peak) peak = state;
    }
    printf("%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n", n, total, wraps, peak);
    return 0;
}
