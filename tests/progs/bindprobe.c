/* Binds a TCP socket to ADDRESS PORT and prints where it really is. */
#include <arpa/inet.h>
#include <netinet/in.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>

int main(int argc, char **argv) {
    if (argc < 3) return 2;
    int s = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in a = { 0 }, got;
    socklen_t l = sizeof got;
    a.sin_family = AF_INET;
    a.sin_port = htons(atoi(argv[2]));
    inet_pton(AF_INET, argv[1], &a.sin_addr);
    if (bind(s, (struct sockaddr *)&a, sizeof a)) { perror("bind"); return 1; }
    getsockname(s, (struct sockaddr *)&got, &l);
    printf("bound %s:%d\n", inet_ntoa(got.sin_addr), ntohs(got.sin_port));
    return 0;
}
