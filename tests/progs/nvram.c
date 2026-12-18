/* Calls the NVRAM functions a router program would, found at run time (they
 * are re-emu's library's): nvram get KEY... | nvram setget KEY VALUE */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

typedef char *(*get_t)(const char *);
typedef int (*set_t)(const char *, const char *);

int main(int argc, char **argv) {
    get_t get = (get_t)dlsym(RTLD_DEFAULT, "nvram_get");
    set_t set = (set_t)dlsym(RTLD_DEFAULT, "nvram_set");
    if (!get || !set) { puts("no nvram functions"); return 3; }
    if (argc >= 4 && !strcmp(argv[1], "setget")) {
        set(argv[2], argv[3]);
        printf("%s=[%s]\n", argv[2], get(argv[2]));
        return 0;
    }
    for (int i = 2; i < argc; i++) {
        char *v = get(argv[i]);
        printf("%s=[%s]\n", argv[i], v ? v : "(null)");
    }
    return 0;
}
