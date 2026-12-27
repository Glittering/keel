#include <inttypes.h>
#include <stdio.h>
#include <stdint.h>

int main(void) {
    int64_t n = 0;
    if (scanf("%" SCNd64, &n) != 1) return 2;
    int64_t total = 0, maxv = 0, minv = 0, above = 0;
    for (int64_t i = 0; i < n; i++) {
        int64_t x = i * 13 + 17;
        total += x;
        if (i == 0) { maxv = x; minv = x; }
        if (x > maxv) maxv = x;
        if (x < minv) minv = x;
        if (x > 1500000) above++;
    }
    printf("%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n",
           n, total, maxv, minv, above);
    return 0;
}
