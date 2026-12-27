#include <stdio.h>
#include <stdlib.h>
#include <time.h>

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

static int cmp_double(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

int main(int argc, char **argv) {
    int n = argc > 1 ? atoi(argv[1]) : 40000;
    double *price = (double *)malloc(sizeof(double) * (size_t)n);
    double *qty = (double *)malloc(sizeof(double) * (size_t)n);
    if (!price || !qty) return 2;
    for (int i = 0; i < n; i++) {
        price[i] = (double)((i * 17) % 500) / 10.0;
        qty[i] = (double)((i % 9) + 1);
    }
    double last = 0.0;
    for (int r = 0; r < 3; r++) {
        double s = 0.0;
        for (int i = 0; i < n; i++) s += price[i] * qty[i];
        last = s;
    }
    const int reps = 31;
    double times[31];
    for (int r = 0; r < reps; r++) {
        double t0 = now_ms();
        double s = 0.0;
        for (int i = 0; i < n; i++) s += price[i] * qty[i];
        double t1 = now_ms();
        last = s;
        times[r] = t1 - t0;
    }
    qsort(times, reps, sizeof(double), cmp_double);
    printf("{\"median_ms\": %.9f, \"reps\": %d, \"checksum\": %.6f}\n",
           times[reps / 2], reps, last);
    free(price);
    free(qty);
    return 0;
}
