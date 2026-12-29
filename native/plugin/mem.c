/* The compiler calls these four on its own. The plugin has no C runtime, so they have to be here. */
#include <stddef.h>

void* memcpy(void* restrict to, const void* restrict from, size_t n)
{
    void* start = to;
    __asm__ volatile("rep movsb" : "+D"(to), "+S"(from), "+c"(n) : : "memory");
    return start;
}

void* memset(void* to, int value, size_t n)
{
    void* start = to;
    __asm__ volatile("rep stosb" : "+D"(to), "+c"(n) : "a"(value) : "memory");
    return start;
}

void* memmove(void* to, const void* from, size_t n)
{
    char* a = to;
    const char* b = from;
    if (a <= b || a >= b + n) return memcpy(to, from, n);
    while (n--) a[n] = b[n];
    return to;
}

int memcmp(const void* x, const void* y, size_t n)
{
    const unsigned char *a = x, *b = y;
    for (; n; n--, a++, b++) if (*a != *b) return *a - *b;
    return 0;
}
