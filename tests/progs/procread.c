/* Prints the first line of the file given, opened the way given:
 * procread open|fopen|access PATH */
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    char b[256];
    if (argc < 3) return 2;
    if (!strcmp(argv[1], "access")) {
        puts(access(argv[2], R_OK) == 0 ? "there" : "missing");
        return 0;
    }
    if (!strcmp(argv[1], "fopen")) {
        FILE *f = fopen(argv[2], "r");
        if (!f) { puts("missing"); return 0; }
        if (!fgets(b, sizeof b, f)) b[0] = 0;
        printf("read: %s", b);
        return 0;
    }
    int fd = open(argv[2], O_RDONLY);
    if (fd < 0) { puts("missing"); return 0; }
    ssize_t n = read(fd, b, sizeof b - 1);
    b[n > 0 ? n : 0] = 0;
    printf("read: %s", b);
    return 0;
}
