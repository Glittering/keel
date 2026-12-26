#include <stdint.h>
#include <stdio.h>
typedef struct { int64_t key; int64_t value; uint8_t active; } Row;
static inline int64_t floor_mod(int64_t a, int64_t b) {
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) r += b;
    return r;
}
static inline int64_t score(Row r) {
    if (r.active) return r.key * 3 + r.value;
    return r.value - r.key;
}
int main(void) {
    int64_t total = 0;
    for (int64_t i = 0; i < 3000000; i++) {
        Row r;
        r.key = i;
        r.value = (i * 7) % 13;
        r.active = (uint8_t)((i % 3) != 0);
        if (r.key % 2 == 0) {
            total = floor_mod(total + score(r) + r.value, 1000003);
        } else {
            total = floor_mod(total + r.value - r.key, 1000003);
        }
    }
    printf("%lld\n", (long long)total);
    return 0;
}
