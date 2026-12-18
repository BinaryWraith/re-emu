/* Dies the way asked: crash null | abort */
#include <stdlib.h>
#include <string.h>

int main(int argc, char **argv) {
    if (argc > 1 && !strcmp(argv[1], "abort")) abort();
    volatile int *p = (int *)(argc > 2 ? 0x10 : 0);
    *p = 1;
    return 0;
}
