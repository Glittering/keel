#include <stdint.h>
#include <stdio.h>
typedef struct { int32_t tag; union { struct { double radius; } Circle; struct { double width; double height; } Rect; } u; } Shape;
static inline double area(Shape s) {
    switch (s.tag) {
        case 0: return 3.0 * s.u.Circle.radius * s.u.Circle.radius;
        case 1: return s.u.Rect.width * s.u.Rect.height;
        default: return 0.0;
    }
}
int main(void) {
    double total = 0.0;
    for (int64_t i = 0; i < 1500000; i++) {
        int64_t m = i % 3;
        Shape s;
        s.tag = 2;
        if (m == 0) {
            s.tag = 0;
            s.u.Circle.radius = 1.5;
        } else if (m == 1) {
            s.tag = 1;
            s.u.Rect.width = 2.0;
            s.u.Rect.height = 3.0;
        }
        total += area(s);
    }
    printf("%.1f\n", total);
    return 0;
}
