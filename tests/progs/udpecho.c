/* A UDP echo daemon on the port given (default 5353): forks into the
 * background once it is bound, as daemons do. */
#include <netinet/in.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

int main(int argc, char **argv) {
    int s = socket(AF_INET, SOCK_DGRAM, 0);
    struct sockaddr_in a = { 0 };
    a.sin_family = AF_INET;
    a.sin_port = htons(argc > 1 ? atoi(argv[1]) : 5353);
    if (bind(s, (struct sockaddr *)&a, sizeof a)) return 1;
    if (fork()) return 0;
    close(0); close(1); close(2);
    char b[2048];
    for (;;) {
        struct sockaddr_in c;
        socklen_t l = sizeof c;
        ssize_t n = recvfrom(s, b, sizeof b, 0, (struct sockaddr *)&c, &l);
        if (n >= 0) sendto(s, b, (size_t)n, 0, (struct sockaddr *)&c, l);
    }
}
