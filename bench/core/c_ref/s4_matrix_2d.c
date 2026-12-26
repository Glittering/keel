#include <stdint.h>
#include <stdio.h>
int main(void) {
    int64_t m[1024] = {0};
    for (int64_t i = 0; i < 32; i++) {
        for (int64_t j = 0; j < 32; j++) {
            m[i * 32 + j] = (i * 32 + j) % 13;
        }
    }
    int64_t s = 0;
    for (int64_t rep = 0; rep < 9000; rep++) {
        for (int64_t i = 0; i < 32; i++) {
            for (int64_t j = 0; j < 32; j++) {
                s = (s + m[i * 32 + j] * (j + 1)) % 1000003;
            }
        }
    }
    printf("%lld\n", (long long)s);
    return 0;
}
