/* Starts another program the way a web server starts its CGI: with an
 * environment of its own making, here an empty one.
 *   execenv execve|execle PROGRAM ARGS...   empty environment
 *   execenv execvp|execlp NAME ARGS...      found through PATH (this one's
 *                                           environment emptied first, but
 *                                           for PATH)
 *   execenv other PROGRAM ARGS...           an LD_PRELOAD of its own choosing */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

extern char **environ;

int main(int argc, char **argv) {
    if (argc < 3) return 2;
    char *none[] = { NULL };
    char *other[] = { "LD_PRELOAD=", NULL };
    static char path[512];
    snprintf(path, sizeof path, "PATH=%s", getenv("PATH") ? getenv("PATH") : "/bin");
    static char *only_path[] = { path, NULL };      /* static: environ outlives main */
    if (!strcmp(argv[1], "execve")) execve(argv[2], argv + 2, none);
    else if (!strcmp(argv[1], "execle")) execle(argv[2], argv[2], argv[3], argv[4], (char *)NULL, none);
    else if (!strcmp(argv[1], "other")) execve(argv[2], argv + 2, other);
    else if (!strcmp(argv[1], "execvp")) { environ = only_path; execvp(argv[2], argv + 2); }
    else if (!strcmp(argv[1], "execlp")) { environ = only_path; execlp(argv[2], argv[2], argv[3], argv[4], (char *)NULL); }
    perror("exec");
    return 1;
}
