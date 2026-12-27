#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

int main(void) {
    int64_t n = 0;
    if (scanf("%" SCNd64, &n) != 1) return 2;
    if (n < 0) return 2;
    int64_t *xs = (int64_t *)malloc((size_t)(n > 0 ? n : 1) * sizeof(int64_t));
    if (!xs) return 3;
    for (int64_t i = 0; i < n; i++) {
        if (scanf("%" SCNd64, &xs[i]) != 1) return 2;
    }
    int64_t total = 0, maxv = 0, minv = 0, above = 0, clamped = 0;
    for (int64_t i = 0; i < n; i++) {
        int64_t v = xs[i];
        if (v < 0) { v = 0; xs[i] = 0; clamped++; }
        total += v;
        if (i == 0) { maxv = v; minv = v; }
        if (v > maxv) maxv = v;
        if (v < minv) minv = v;
        if (v > 80) above++;
    }
    printf("%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n%" PRId64 "\n",
           n, total, maxv, minv, above, clamped);
    for (int64_t i = 0; i < n; i++) {
        if (i > 0) putchar(' ');
        printf("%" PRId64, xs[i]);
    }
    putchar('\n');
    free(xs);
    return 0;
}
