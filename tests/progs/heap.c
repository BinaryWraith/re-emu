/* Heap mistakes for --malloc-guard: heap ok|overflow|underflow|uaf|double */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(int argc, char **argv) {
    const char *how = argc > 1 ? argv[1] : "ok";
    volatile char *p = malloc(13);
    if (!p) return 3;
    p[0] = 'a'; p[12] = 'z';                    /* all of it is usable */
    if (!strcmp(how, "overflow")) p[13] = 'X';  /* one byte too far */
    if (!strcmp(how, "underflow")) p[-1] = 'X';
    if (!strcmp(how, "uaf")) { free((void *)p); p[0] = 'X'; }
    if (!strcmp(how, "double")) { free((void *)p); free((void *)p); }
    puts("survived");
    return 0;
}
