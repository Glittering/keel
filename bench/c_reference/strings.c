#include <stdio.h>
#include <stdlib.h>
#include <string.h>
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
    int words = argc > 1 ? atoi(argv[1]) : 30000;
    const char *parts[] = {"alpha", "beta", "gamma", "delta", "epsilon"};
    size_t total_len = 0;
    for (int i = 0; i < words; i++) {
        total_len += strlen(parts[i % 5]);
        if (i + 1 < words) total_len += 1;
    }
    char *buf = (char *)malloc(total_len + 1);
    if (!buf) return 2;
    size_t pos = 0;
    for (int i = 0; i < words; i++) {
        const char *w = parts[i % 5];
        size_t len = strlen(w);
        memcpy(buf + pos, w, len);
        pos += len;
        if (i + 1 < words) buf[pos++] = ' ';
    }
    buf[pos] = '\0';
    const long n = (long)pos;
    double last = 0.0;
    for (int r = 0; r < 3; r++) {
        double s = 0.0;
        for (long i = 0; i < n; i++) {
            if (buf[i] != ' ') s += 1.0;
        }
        last = s;
    }
    const int reps = 31;
    double times[31];
    for (int r = 0; r < reps; r++) {
        double t0 = now_ms();
        double s = 0.0;
        for (long i = 0; i < n; i++) {
            if (buf[i] != ' ') s += 1.0;
        }
        double t1 = now_ms();
        last = s;
        times[r] = t1 - t0;
    }
    qsort(times, reps, sizeof(double), cmp_double);
    printf("{\"median_ms\": %.9f, \"reps\": %d, \"checksum\": %.6f}\n",
           times[reps / 2], reps, last);
    free(buf);
    return 0;
}
