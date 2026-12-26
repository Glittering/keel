#include <stdint.h>
#include <stdio.h>
static int64_t rec(int64_t n, int64_t acc) {
    if (n <= 0) {
        return acc;
    }
    int64_t s = 0;
    for (int64_t i = 0; i < 8000; i++) {
        s = (s + n + i) % 1000003;
    }
    return rec(n - 1, acc + s);
}
int main(void) {
    printf("%lld\n", (long long)rec(700, 0));
    return 0;
}
