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
    int m = argc > 1 ? atoi(argv[1]) : 400;
    int n = argc > 2 ? atoi(argv[2]) : 400;
    double *xs = (double *)malloc(sizeof(double) * (size_t)m);
    double *ys = (double *)malloc(sizeof(double) * (size_t)n);
    if (!xs || !ys) return 2;
    for (int i = 0; i < m; i++) xs[i] = (double)((i * 13) % 100) / 8.0 - 6.0;
    for (int i = 0; i < n; i++) ys[i] = (double)((i * 29) % 100) / 8.0 - 6.0;
    double last = 0.0;
    for (int r = 0; r < 3; r++) {
        double s = 0.0;
        for (int i = 0; i < m; i++) {
            double x = xs[i];
            for (int j = 0; j < n; j++) s += x * ys[j];
        }
        last = s;
    }
    const int reps = 21;
    double times[21];
    for (int r = 0; r < reps; r++) {
        double t0 = now_ms();
        double s = 0.0;
        for (int i = 0; i < m; i++) {
            double x = xs[i];
            for (int j = 0; j < n; j++) s += x * ys[j];
        }
        double t1 = now_ms();
        last = s;
        times[r] = t1 - t0;
    }
    qsort(times, reps, sizeof(double), cmp_double);
    printf("{\"median_ms\": %.9f, \"reps\": %d, \"checksum\": %.6f}\n",
           times[reps / 2], reps, last);
    free(xs);
    free(ys);
    return 0;
}
