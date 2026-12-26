#include <stdint.h>
#include <stdio.h>
int main(void) {
    int64_t s = 0;
    for (int64_t i = 0; i < 12000000; i++) {
        s = (s + i * 3) % 1000003;
    }
    printf("%lld\n", (long long)s);
    return 0;
}
