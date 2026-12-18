/* A fuzzing target: reads its input from stdin and aborts on one that starts
 * "BUG!" (a seed of "BUG?" is one byte away). */
#include <stdlib.h>
#include <unistd.h>

int main(void) {
    char b[64] = { 0 };
    ssize_t n = read(0, b, sizeof b - 1);
    if (n >= 4 && b[0] == 'B' && b[1] == 'U' && b[2] == 'G' && b[3] == '!') abort();
    return 0;
}
