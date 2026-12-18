/* Loads and stores at misaligned addresses, as vendor MIPS code does and a
 * MIPS router's kernel finishes for it: lw, lhu, lh, sw, sh. Under QEMU each
 * is a SIGBUS unless re-emu finishes it (--fix-unaligned). */
#include <stdio.h>

static unsigned char buf[16] __attribute__((aligned(8)));

int main(void) {
    for (int i = 0; i < 16; i++) buf[i] = (unsigned char)(i + 1);
    buf[9] = 0xff; buf[10] = 0xfe;
    volatile unsigned *p32 = (volatile unsigned *)(buf + 1);
    volatile unsigned short *p16 = (volatile unsigned short *)(buf + 5);
    volatile short *s16 = (volatile short *)(buf + 9);
    unsigned a = *p32;
    unsigned b = *p16;
    int c = *s16;
    printf("lw=%08x lhu=%04x lh=%d\n", a, b, c);
    *p32 = 0xdeadbeef;
    *p16 = 0xcafe;
    printf("sw=%02x%02x%02x%02x sh=%02x%02x next=%02x\n", buf[1], buf[2], buf[3], buf[4], buf[5], buf[6], buf[7]);
    return 0;
}
