/* re-emu-preload.c - LD_PRELOAD helper for firmware programs under qemu-user.
 *
 * Two jobs: answering NVRAM calls (below), and keeping the program's network
 * services on this machine (bind(), at the end of the file).
 *
 * NVRAM. Router firmware reads its settings with nvram_get() from a flash partition
 * that doesn't exist under emulation; the call returns NULL and the binary
 * crashes or exits. This answers those calls instead:
 *
 *   - Values come from a key=value file (NVRAM_INI, default /.re-emu/nvram.ini
 *     inside the emulated root). Lines starting with # are comments.
 *   - An unknown key returns "" rather than NULL: NULL is what crashes most
 *     router binaries, and "" usually lets them run far enough to show what
 *     they really wanted. Each miss is logged to stderr ("[nvram] MISS: key")
 *     and appended to NVRAM_MISSING (default /.re-emu/nvram.missing), which
 *     re-emu lists when the program exits.
 *   - nvram_set() and friends store values in memory for the rest of the run.
 *
 * Built by re-emu with clang -nostdlib for whichever CPU the firmware uses.
 * No headers and no libc at link time: the few POSIX calls below (open, read,
 * write, close, getenv) resolve at load time from whatever libc the router
 * binary already loaded - uClibc, musl or glibc - so one build works with all
 * of them. (bind() itself goes straight to the kernel: see the end.)
 */
typedef unsigned long size_t;
typedef long ssize_t;
int open(const char *, int, ...);
ssize_t read(int, void *, size_t);
ssize_t write(int, const void *, size_t);
int close(int);
char *getenv(const char *);
int vsnprintf(char *, size_t, const char *, __builtin_va_list) __attribute__((weak));
int *__errno_location(void) __attribute__((weak));  /* absent in some old uClibc */

/* open() flags are the same on every Linux architecture except MIPS. */
#define O_RDONLY 0
#define O_WRONLY 1
#if defined(__mips__)
#  define O_APPEND 0x0008
#  define O_CREAT  0x0100
#else
#  define O_APPEND 02000
#  define O_CREAT  0100
#endif

#define MAX_KEYS 16384
#define POOL     (2 * 1024 * 1024)

static char pool[POOL];
static size_t pool_used;
static const char *keys[MAX_KEYS], *vals[MAX_KEYS];
static int nkeys, loaded;

static size_t slen(const char *s) { size_t n = 0; while (s[n]) n++; return n; }
static int seq(const char *a, const char *b) {
    while (*a && *a == *b) { a++; b++; }
    return *a == *b;
}
static void say(const char *s) { write(2, s, slen(s)); }

/* Settings: the environment, or else /.re-emu/env (KEY=VALUE lines, written
 * by re-emu for every run). Web servers clear the environment of the CGI
 * programs they start (uhttpd does), and those still need to find, say, the
 * flash image or the NVRAM file. */
/* Set while cfg() reads /.re-emu/env. That open() is this library's own
 * (below), which asks cfg() for its settings in turn: an answer given then
 * is "not set", whatever the file says, and must not be remembered. */
static int cfg_busy;
static const char *cfg(const char *name) {
    const char *v = getenv(name);
    if (v) return v;
    static char buf[4096];
    static int state;                       /* 0 unread, 1 read, -1 none */
    if (!state) {
        state = -1;
        cfg_busy = 1;
        int fd = open("/.re-emu/env", O_RDONLY);
        if (fd >= 0) {
            ssize_t n = read(fd, buf, sizeof buf - 1);
            close(fd);
            cfg_busy = 0;
            if (n > 0) {
                buf[n] = 0;
                for (ssize_t i = 0; i < n; i++) if (buf[i] == '\n') buf[i] = 0;
                state = 1;
            }
        }
        cfg_busy = 0;
    }
    if (state != 1) return 0;
    size_t len = slen(name);
    for (char *p = buf; *p || p[1]; ) {
        if (!*p) { p++; continue; }
        size_t i = 0;
        while (i < len && p[i] == name[i]) i++;
        if (i == len && p[i] == '=') return p + i + 1;
        p += slen(p);
    }
    return 0;
}

/* Proof that the library loaded. Some firmware loaders are built without
 * LD_PRELOAD support (TP-Link's Realtek uClibc is one) and skip it silently,
 * which would leave bind() unhooked. re-emu names a marker file in
 * RE_EMU_LOADED and warns when nothing creates it. */
/* Registered as the library's DT_INIT (-Wl,-init=re_emu_loaded): old uClibc
 * runs DT_INIT but never .init_array. And as a constructor too (at the end
 * of this file): musl on ARM, AArch64 and RISC-V runs .init_array but never
 * DT_INIT. Loaders that run both get here twice: once is enough. */
static void fz_at_load(void);
static void ld_tick(void);            /* --loaded: note the loader's module list */
static void exec_seen(void);
static void ms_at_load(void);
static void ex_at_load(void);         /* how this library came in, for the programs this one starts */
void re_emu_loaded(void) {
    static int done;
    if (done) return;
    done = 1;
    ex_at_load();
    ms_at_load();
    fz_at_load();
    exec_seen();
    if (getenv("RE_EMU_PROBE")) write(2, "[re-emu-preload-loaded]\n", 24);
    const char *p = getenv("RE_EMU_LOADED");
    if (p && *p) {
        int fd = open(p, O_WRONLY | O_CREAT, 0644);
        if (fd >= 0) close(fd);
    }
}

/* Copies n bytes of s into the pool; returns 0 when the pool is full. */
static const char *keep(const char *s, size_t n) {
    if (pool_used + n + 1 > POOL) {
        static int said;
        if (!said++) say("[nvram] re-emu's store is full: further nvram_set values are dropped\n");
        return 0;
    }
    char *d = pool + pool_used;
    for (size_t i = 0; i < n; i++) d[i] = s[i];
    d[n] = 0;
    pool_used += n + 1;
    return d;
}

static int find(const char *k) {
    for (int i = nkeys - 1; i >= 0; i--)    /* newest first: sets override */
        if (seq(keys[i], k)) return i;
    return -1;
}

/* The same, for a key that isn't NUL-terminated (a line of the file). */
static int findn(const char *k, size_t kn) {
    for (int i = nkeys - 1; i >= 0; i--) {
        const char *a = keys[i];
        size_t j = 0;
        while (j < kn && a[j] && a[j] == k[j]) j++;
        if (j == kn && !a[j]) return i;
    }
    return -1;
}

/* Nothing is copied that is already there: a daemon that sets the same keys
 * in a loop (a status, a counter) would otherwise fill the pool, a key and
 * a value at a time. A value that can't be kept leaves the old one. */
static void put(const char *k, size_t kn, const char *v, size_t vn) {
    int i = findn(k, kn);
    if (i >= 0) {
        const char *old = vals[i];
        size_t j = 0;
        while (j < vn && old[j] && old[j] == v[j]) j++;
        if (j == vn && !old[j]) return;
        const char *val = vn ? keep(v, vn) : "";
        if (val) vals[i] = val;
        return;
    }
    if (nkeys >= MAX_KEYS) return;
    const char *key = keep(k, kn), *val = key ? (vn ? keep(v, vn) : "") : 0;
    if (!key || !val) return;
    keys[nkeys] = key; vals[nkeys] = val; nkeys++;
}

static void load(void) {
    static char buf[2 * 1024 * 1024];
    const char *path = cfg("NVRAM_INI");
    loaded = 1;
    int fd = open(path ? path : "/.re-emu/nvram.ini", O_RDONLY);
    if (fd < 0) return;
    ssize_t n, total = 0;
    while (total < (ssize_t)sizeof buf - 1 && (n = read(fd, buf + total, sizeof buf - 1 - total)) > 0)
        total += n;
    close(fd);
    buf[total > 0 ? total : 0] = 0;

    for (char *line = buf; *line; ) {
        char *end = line;
        while (*end && *end != '\n') end++;
        char *eq = line;
        while (eq < end && *eq != '=') eq++;
        char *vend = end;
        if (vend > line && vend[-1] == '\r') vend--;
        if (*line != '#' && eq < end && eq > line)
            put(line, eq - line, eq + 1, vend - eq - 1);
        line = *end ? end + 1 : end;
    }
}

static void note_miss(const char *k) {
    say("[nvram] MISS: "); say(k); say("\n");
    const char *path = cfg("NVRAM_MISSING");
    int fd = open(path ? path : "/.re-emu/nvram.missing", O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (fd < 0) return;
    write(fd, k, slen(k));
    write(fd, "\n", 1);
    close(fd);
}

static const char *lookup(const char *k) {
    if (!loaded) load();
    if (!k) return "";
    int i = find(k);
    if (i >= 0) return vals[i];
    note_miss(k);
    put(k, slen(k), "", 0);     /* log each missing key once per run */
    return "";
}

static int store(const char *k, const char *v) {
    if (!loaded) load();
    if (!k) return -1;
    if (!v) v = "";
    put(k, slen(k), v, slen(v));
    return 0;
}

static int to_int(const char *s) {
    int sign = 1, n = 0;
    while (*s == ' ') s++;
    if (*s == '-') { sign = -1; s++; }
    while (*s >= '0' && *s <= '9') n = n * 10 + (*s++ - '0');
    return sign * n;
}

/* Two calling conventions share these names. Broadcom's: nvram_get(name),
 * nvram_set(name, value). Ralink/MediaTek's SDK: nvram_get(block, name),
 * nvram_set(block, name, value), where block is a small number (0 = the
 * main settings). A real pointer is never that small, so a first argument
 * under 4096 means the Ralink form and the name is the next argument. */
#define IS_BLOCK(p) ((unsigned long)(p) < 4096)

/* Broadcom / generic (and Ralink, see above) */
char *nvram_get(const char *k, const char *k2)     { return (char *)lookup(IS_BLOCK(k) ? k2 : k); }
char *nvram_safe_get(const char *k)                { return (char *)lookup(k); }
int   nvram_get_int(const char *k)                 { return to_int(lookup(k)); }
int   nvram_match(const char *k, const char *v)    { return v && seq(lookup(k), v); }
int   nvram_invmatch(const char *k, const char *v) { return !v || !seq(lookup(k), v); }
int   nvram_set(const char *k, const char *v, const char *v2) {
    return IS_BLOCK(k) ? store(v, v2) : store(k, v);
}
int   nvram_unset(const char *k, const char *k2)   { return store(IS_BLOCK(k) ? k2 : k, ""); }
int   nvram_commit(void)                           { return 0; }
int   nvram_init(void *p)                          { (void)p; return 0; }
/* Ralink / MediaTek: always (block, name ...) */
char *nvram_bufget(int i, const char *k)                { (void)i; return (char *)lookup(k); }
int   nvram_bufset(int i, const char *k, const char *v) { (void)i; return store(k, v); }
int   nvram_bufunset(int i, const char *k)              { (void)i; return store(k, ""); }
char *nvram_default_get(int i, const char *k)           { (void)i; return (char *)lookup(k); }
/* Netgear (acos) */
char *acosNvramConfig_get(const char *k)                     { return (char *)lookup(k); }
int   acosNvramConfig_set(const char *k, const char *v)      { return store(k, v); }
int   acosNvramConfig_write(const char *k, const char *v)    { return store(k, v); }
int   acosNvramConfig_unset(const char *k)                   { return store(k, ""); }
int   acosNvramConfig_match(const char *k, const char *v)    { return v && seq(lookup(k), v); }
int   acosNvramConfig_invmatch(const char *k, const char *v) { return !v || !seq(lookup(k), v); }
int   acosNvramConfig_save(void)                             { return 0; }
int   acosNvramConfig_init(char *mount)                      { (void)mount; return 0; }
char *acos_nvram_get(const char *k)                          { return (char *)lookup(k); }
int   acos_nvram_set(const char *k, const char *v)           { return store(k, v); }
int   acos_nvram_unset(const char *k)                        { return store(k, ""); }
int   acos_nvram_commit(void)                                { return 0; }
int   acos_nvram_init(void)                                  { return 0; }

/* The rest follow FirmAE's libnvram aliases (github.com/pr0v3rbs/FirmAE,
 * sources/libnvram/alias.c), which list the vendor variants. */
char *_nvram_get(const char *k)                               { return (char *)lookup(k); }
char *nvram_get_adv(int unit, const char *k)                  { (void)unit; return (char *)lookup(k); }
int   nvram_set_adv(int unit, const char *k, const char *v)   { (void)unit; return store(k, v); }
/* D-Link */
char *artblock_get(const char *k)                             { return (char *)lookup(k); }
char *artblock_fast_get(const char *k)                        { return (char *)lookup(k); }
char *artblock_safe_get(const char *k)                        { return (char *)lookup(k); }
int   artblock_set(const char *k, const char *v)              { return store(k, v); }
/* envram: the value is copied into the caller's buffer */
int envram_get(const char *k, char *buf) {
    const char *v = lookup(k);
    if (!buf) return -1;
    size_t i = 0;
    for (; v[i]; i++) buf[i] = v[i];
    buf[i] = 0;
    return 0;
}
int envram_set(const char *k, const char *v)      { return store(k, v); }
int envram_unset(const char *k)                   { return store(k, ""); }
int envram_match(const char *k, const char *v)    { return v && seq(lookup(k), v); }
int envram_commit(void)                           { return 0; }
int envram_load(void)                             { return 0; }
/* Names built from a format: nvram_nget("wl%d_ssid", 0) */
static const char *fmt_key(const char *fmt, __builtin_va_list ap) {
    static char key[256];
    if (!vsnprintf) return fmt;              /* a libc without it: unlikely */
    vsnprintf(key, sizeof key, fmt, ap);
    return key;
}
char *nvram_nget(const char *fmt, ...) {
    __builtin_va_list ap; __builtin_va_start(ap, fmt);
    const char *k = fmt_key(fmt, ap);
    __builtin_va_end(ap);
    return (char *)lookup(k);
}
int nvram_nset(const char *v, const char *fmt, ...) {
    __builtin_va_list ap; __builtin_va_start(ap, fmt);
    const char *k = fmt_key(fmt, ap);
    __builtin_va_end(ap);
    return store(k, v);
}
int nvram_nmatch(const char *v, const char *fmt, ...) {
    __builtin_va_list ap; __builtin_va_start(ap, fmt);
    const char *k = fmt_key(fmt, ap);
    __builtin_va_end(ap);
    return v && seq(lookup(k), v);
}

/* ---------------------------------------------------------------------------
 * Network. Under qemu-user the firmware's services listen on this machine's
 * own network, and firmware under test is often deliberately vulnerable (a
 * backdoor shell on 0.0.0.0 is reachable by everyone on the LAN). So, unless
 * RE_EMU_BIND=expose:
 *   - every IPv4 bind goes to 127.0.0.1 and every IPv6 bind to ::1. That also
 *     rescues programs that bind to the router's own LAN address
 *     (192.168.1.1), which doesn't exist here.
 *   - ports below RE_EMU_LOWPORT (re-emu sets it from the kernel's
 *     ip_unprivileged_port_start, 1024 by default) move up by RE_EMU_SHIFT
 *     (8000: 80 -> 8080, 443 -> 8443), since only root may use them. This
 *     applies with RE_EMU_BIND=expose too.
 * Each change is logged once to stderr. The real bind is a direct system
 * call, in a few lines of assembly per CPU: no dlsym() (old uClibc keeps it
 * in a separate libdl) and no syscall() (old uClibc doesn't have it at all -
 * a WRT54GL's 2013 firmware crashed calling it).
 */
#if defined(__aarch64__) || (defined(__riscv) && __riscv_xlen == 64)
#  define SYS_BIND 200
#elif defined(__arm__)
#  define SYS_BIND 282
#elif defined(__mips__) && defined(__mips_n64)
#  define SYS_BIND 5048
#elif defined(__mips__) && defined(__mips_n32)
#  define SYS_BIND 6048
#elif defined(__mips__)
#  define SYS_BIND 4169
#elif defined(__x86_64__)
#  define SYS_BIND 49
#elif defined(__powerpc__)
#  define SYS_BIND 327
#endif

#if defined(__aarch64__) || (defined(__riscv) && __riscv_xlen == 64)
#  define SYS_EXECVE 221
#elif defined(__arm__) || defined(__powerpc__)
#  define SYS_EXECVE 11
#elif defined(__mips__) && defined(__mips_n64)
#  define SYS_EXECVE 5057
#elif defined(__mips__) && defined(__mips_n32)
#  define SYS_EXECVE 6057
#elif defined(__mips__)
#  define SYS_EXECVE 4011
#elif defined(__x86_64__)
#  define SYS_EXECVE 59
#endif

#if defined(__aarch64__) || (defined(__riscv) && __riscv_xlen == 64)
#  define SYS_SETPRIORITY 140
#elif defined(__arm__) || defined(__powerpc__)
#  define SYS_SETPRIORITY 97
#elif defined(__mips__) && defined(__mips_n64)
#  define SYS_SETPRIORITY 5138
#elif defined(__mips__) && defined(__mips_n32)
#  define SYS_SETPRIORITY 6138
#elif defined(__mips__)
#  define SYS_SETPRIORITY 4097
#elif defined(__x86_64__)
#  define SYS_SETPRIORITY 141
#endif

#if defined(__aarch64__) || (defined(__riscv) && __riscv_xlen == 64)
#  define SYS_IOCTL 29
#elif defined(__arm__)
#  define SYS_IOCTL 54
#elif defined(__mips__) && defined(__mips_n64)
#  define SYS_IOCTL 5015
#elif defined(__mips__) && defined(__mips_n32)
#  define SYS_IOCTL 6015
#elif defined(__mips__)
#  define SYS_IOCTL 4054
#elif defined(__x86_64__)
#  define SYS_IOCTL 16
#elif defined(__powerpc__)
#  define SYS_IOCTL 54
#endif

#ifdef SYS_BIND
typedef unsigned int socklen_t;

/* A 3-argument system call straight to the kernel; returns -errno on failure. */
static long raw_sys3(long nr, long fd, const void *addr, long len) {
#if defined(__mips__)
    register long v0 __asm__("$2") = nr;
    register long a0 __asm__("$4") = fd;
    register long a1 __asm__("$5") = (long)addr;
    register long a2 __asm__("$6") = len;
    register long a3 __asm__("$7");
    __asm__ volatile(".set noreorder\n\tsyscall\n\t.set reorder"
                     : "+r"(v0), "=r"(a3) : "r"(a0), "r"(a1), "r"(a2)
                     : "$1", "$3", "$8", "$9", "$10", "$11", "$12", "$13", "$14", "$15",
                       "$24", "$25", "hi", "lo", "memory");
    return a3 ? -v0 : v0;                 /* a3 set: v0 holds the errno */
#elif defined(__arm__)
    register long r0 __asm__("r0") = fd;
    register long r1 __asm__("r1") = (long)addr;
    register long r2 __asm__("r2") = len;
    register long r7 __asm__("r7") = nr;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r7) : "memory");
    return r0;
#elif defined(__aarch64__)
    register long x0 __asm__("x0") = fd;
    register long x1 __asm__("x1") = (long)addr;
    register long x2 __asm__("x2") = len;
    register long x8 __asm__("x8") = nr;
    __asm__ volatile("svc 0" : "+r"(x0) : "r"(x1), "r"(x2), "r"(x8) : "memory");
    return x0;
#elif defined(__x86_64__)
    long ret;
    __asm__ volatile("syscall" : "=a"(ret)
                     : "a"(nr), "D"(fd), "S"(addr), "d"(len)
                     : "rcx", "r11", "memory");
    return ret;
#elif defined(__powerpc__)
    register long r0 __asm__("r0") = nr;
    register long r3 __asm__("r3") = fd;
    register long r4 __asm__("r4") = (long)addr;
    register long r5 __asm__("r5") = len;
    __asm__ volatile("sc\n\tbns+ 1f\n\tneg %1, %1\n1:"
                     : "+r"(r0), "+r"(r3) : "r"(r4), "r"(r5)
                     : "cr0", "r6", "r7", "r8", "r9", "r10", "r11", "r12", "ctr", "xer", "memory");
    return r3;
#elif defined(__riscv)
    register long a0 __asm__("a0") = fd;
    register long a1 __asm__("a1") = (long)addr;
    register long a2 __asm__("a2") = len;
    register long a7 __asm__("a7") = nr;
    __asm__ volatile("ecall" : "+r"(a0) : "r"(a1), "r"(a2), "r"(a7) : "memory");
    return a0;
#endif
}

static long raw_bind(long fd, const void *addr, long len) {
    return raw_sys3(SYS_BIND, fd, addr, len);
}

static int sys_bind(int fd, const void *addr, socklen_t len) {
    long r = raw_bind(fd, addr, len);
    if (r < 0 && r > -4096) {
        if (__errno_location) *__errno_location() = (int)-r;
        return -1;
    }
    return (int)r;
}

static int env_int(const char *name, int dflt) {
    const char *s = cfg(name);
    return s && *s ? to_int(s) : dflt;
}

static void put_num(char **p, unsigned n) {
    char t[12]; int i = 0;
    do { t[i++] = '0' + n % 10; n /= 10; } while (n);
    while (i) *(*p)++ = t[--i];
}

static void put_addr(char **p, const unsigned char *a, int v6) {
    if (!v6) {
        for (int i = 0; i < 4; i++) { if (i) *(*p)++ = '.'; put_num(p, a[i]); }
        return;
    }
    static const char hex[] = "0123456789abcdef";
    int zero = 1, loop = 1;
    for (int i = 0; i < 16; i++) { if (a[i]) zero = 0; if (a[i] != (i == 15)) loop = 0; }
    if (zero || loop) {                            /* the two that matter here */
        const char *s = zero ? "[::]" : "[::1]";
        while (*s) *(*p)++ = *s++;
        return;
    }
    *(*p)++ = '[';
    for (int i = 0; i < 16; i += 2) {
        if (i) *(*p)++ = ':';
        unsigned w = a[i] << 8 | a[i + 1];
        int started = 0;
        for (int sh = 12; sh >= 0; sh -= 4) {
            unsigned d = (w >> sh) & 15;
            if (d || started || sh == 0) { *(*p)++ = hex[d]; started = 1; }
        }
    }
    *(*p)++ = ']';
}

static void log_bind(const unsigned char *from, unsigned fport, const unsigned char *to,
                     unsigned tport, int v6) {
    char buf[200], *p = buf;
    const char *pre = "[re-emu] bind ";
    while (*pre) *p++ = *pre++;
    put_addr(&p, from, v6); *p++ = ':'; put_num(&p, fport);
    const char *mid = " -> ";
    while (*mid) *p++ = *mid++;
    put_addr(&p, to, v6); *p++ = ':'; put_num(&p, tport);
    *p++ = '\n';
    write(2, buf, p - buf);
}

static int bind_rewrite(int fd, const void *addr, socklen_t len) {
    unsigned char sa[128];
    const unsigned char *in = addr;
    if (!addr || len < 8 || len > sizeof sa)
        return sys_bind(fd, addr, len);
    unsigned family = *(const unsigned short *)in;
    int v6 = family == 10;                         /* AF_INET6 on every Linux */
    if (!(family == 2 || (v6 && len >= 24)))       /* not AF_INET/AF_INET6 */
        return sys_bind(fd, addr, len);

    for (socklen_t i = 0; i < len; i++) sa[i] = in[i];
    unsigned char *ip = sa + (v6 ? 8 : 4);
    unsigned port = sa[2] << 8 | sa[3];
    int expose = 0;
    const char *mode = cfg("RE_EMU_BIND");
    if (mode && seq(mode, "expose")) expose = 1;
    /* Its own network namespace: any address it has is fine as it is. Only
     * one it lacks (the router's LAN address, when it isn't the one re-emu
     * gave it) goes to loopback, as below. */
    if (mode && seq(mode, "netns")) {
#if defined(__mips__)
        long eaddrnotavail = 126;
#else
        long eaddrnotavail = 99;
#endif
        long r = raw_bind(fd, addr, len);
        if (r != -eaddrnotavail) {
            if (r < 0 && r > -4096) {
                if (__errno_location) *__errno_location() = (int)-r;
                return -1;
            }
            return (int)r;
        }
    }

    int changed = 0;
    if (!expose) {
        int loop = v6 ? 1 : ip[0] == 127;
        if (v6) for (int i = 0; i < 15; i++) if (ip[i]) loop = 0;
        if (v6 && ip[15] != 1) loop = 0;
        if (!loop) {
            for (int i = 0; i < (v6 ? 16 : 4); i++) ip[i] = 0;
            if (v6) ip[15] = 1; else { ip[0] = 127; ip[3] = 1; }
            changed = 1;
        }
    }
    unsigned low = env_int("RE_EMU_LOWPORT", 0), shift = env_int("RE_EMU_SHIFT", 8000);
    if (port && port < low && port + shift < 65536) {
        port += shift;
        sa[2] = port >> 8; sa[3] = port & 255;
        changed = 1;
    }
    if (changed) {
        /* Log each (port, family) once: daemons re-bind in loops. */
        static unsigned seen[64];
        static int nseen;
        unsigned fport = in[2] << 8 | in[3], key = fport << 1 | v6;
        int dup = 0;
        for (int i = 0; i < nseen; i++) if (seen[i] == key) dup = 1;
        if (!dup) {
            if (nseen < 64) seen[nseen++] = key;
            log_bind(in + (v6 ? 8 : 4), fport, ip, port, v6);
        }
    }
    return sys_bind(fd, sa, len);
}
#endif

/* Priority. Boot scripts start daemons with "nice -n -10 uhttpd": on the
 * device that's root, here a user namespace, where raising a priority is
 * refused and busybox nice gives up without starting the daemon. Under
 * emulation priority makes no difference, so a refusal to raise it is
 * taken as done. */
#if defined(SYS_BIND) && defined(SYS_SETPRIORITY)
int setpriority(int which, unsigned who, int prio) {
    long r = raw_sys3(SYS_SETPRIORITY, which, (const void *)(long)who, prio);
    if (r == -1 || r == -13) return 0;               /* EPERM, EACCES */
    if (r < 0 && r > -4096) {
        if (__errno_location) *__errno_location() = (int)-r;
        return -1;
    }
    return 0;
}
#endif

/* Flash. Realtek-based TP-Link routers (Archer AX18 and similar) read their
 * flash partitions through /dev/flash_chrdev: read() of 4 bytes returns a
 * capability word, and ioctl(fd, 0x..b3NN, req) reads (NN=1) or writes
 * (NN=2) it, with req = {offset, length, buffer, length, flag} as 32-bit
 * words (TP-Link's libnvrammanager.so: nvram_flash_read2, ..._write2). A
 * write with flag 1 (..._write_tp_partition) gets TP-Link's 8-byte partition
 * header put in front by the driver.
 * re-emu makes /dev/flash_chrdev a small file holding that capability word,
 * names it in RE_EMU_FLASH_DEV, and serves the flash itself from
 * RE_EMU_FLASH_IMG: a flash image re-emu assembles from the firmware's own
 * upgrade file, or a real chip dump (flash-dump). Writes go to the image,
 * so settings the firmware saves survive between runs. */
#if defined(SYS_BIND) && defined(SYS_IOCTL)
long lseek(int, long, int);
ssize_t readlink(const char *, char *, size_t);

static int is_flash_fd(int fd, const char *dev) {
    char path[32], *p = path, link[160];
    const char *pre = "/proc/self/fd/";
    while (*pre) *p++ = *pre++;
    put_num(&p, (unsigned)fd);
    *p = 0;
    ssize_t n = readlink(path, link, sizeof link - 1);
    if (n <= 0) return 0;
    link[n] = 0;
    return seq(link, dev);
}

static int flash_rw(int writing, unsigned off, unsigned char *buf, unsigned len) {
    const char *img = cfg("RE_EMU_FLASH_IMG");
    if (!img || !*img) return -1;
    int fd = open(img, writing ? O_WRONLY : O_RDONLY);
    if (fd < 0) return -1;
    int ok = lseek(fd, (long)off, 0) == (long)off;
    unsigned done = 0;
    while (ok && done < len) {
        ssize_t n = writing ? write(fd, buf + done, len - done) : read(fd, buf + done, len - done);
        if (n < 0 || (n == 0 && writing)) { ok = 0; break; }
        if (n == 0) {                       /* past the image's end: erased flash */
            while (done < len) buf[done++] = 0xff;
            break;
        }
        done += (unsigned)n;
    }
    close(fd);
    return ok ? 0 : -1;
}

static void flash_note(unsigned req) {
    static int said;
    if (said++) return;
    char m[96], *p = m;
    const char *s = "[re-emu] flash: ioctl request ";
    while (*s) *p++ = *s++;
    put_num(&p, req & 0xff);
    s = " isn't modelled; answered with success\n";
    while (*s) *p++ = *s++;
    write(2, m, p - m);
}

int ioctl(int fd, unsigned long req, ...) {
    __builtin_va_list ap;
    __builtin_va_start(ap, req);
    void *arg = __builtin_va_arg(ap, void *);
    __builtin_va_end(ap);
    const char *dev = cfg("RE_EMU_FLASH_DEV");
    if (sizeof(void *) == 4 && dev && *dev && ((req >> 8) & 0xff) == 0xb3 && is_flash_fd(fd, dev)) {
        unsigned *r = arg;
        unsigned nr = req & 0xff;
        if (nr == 1 || nr == 2) {
            if (cfg("RE_EMU_FLASH_LOG")) {          /* -E RE_EMU_FLASH_LOG=1 */
                static const char hex[] = "0123456789abcdef";
                char m[64], *p = m;
                const char *t = nr == 2 ? "[re-emu] flash write 0x" : "[re-emu] flash read  0x";
                while (*t) *p++ = *t++;
                for (int sh = 28; sh >= 0; sh -= 4) *p++ = hex[(r[0] >> sh) & 15];
                *p++ = ' '; *p++ = '+';
                put_num(&p, r[1]);
                *p++ = '\n';
                write(2, m, p - m);
            }
            unsigned off = r[0];
            if (nr == 2 && r[4] == 1) {
                /* flag 1 (nvram_flash_write_tp_partition): the driver puts
                 * TP-Link's partition header first, the length big-endian
                 * and 4 zero bytes; reading back is done in user space. */
                unsigned char h[8] = { r[1] >> 24, r[1] >> 16, r[1] >> 8, r[1], 0, 0, 0, 0 };
                if (flash_rw(1, off, h, 8) != 0) goto fail;
                off += 8;
            }
            if (flash_rw(nr == 2, off, (unsigned char *)(unsigned long)r[2], r[1]) == 0)
                return 0;
        fail:
            if (__errno_location) *__errno_location() = 5;      /* EIO */
            return -1;
        }
        flash_note((unsigned)req);
        return 0;
    }
    long ret = raw_sys3(SYS_IOCTL, fd, (const void *)req, (long)arg);
    if (ret < 0 && ret > -4096) {
        if (__errno_location) *__errno_location() = (int)-ret;
        return -1;
    }
    return (int)ret;
}
#endif


/* -- Fuzzing a network daemon: re-emu --fuzz --fuzz-net udp:PORT|tcp:PORT ---
 *
 * AFL++ gives a program one input per run, on stdin. A daemon reads packets,
 * not stdin, and never ends. With RE_EMU_FUZZ_NET set, this library bridges
 * the two, without changing the daemon:
 *
 *   - bind() to that port (UDP, or TCP for a listening socket) is noted.
 *   - The first time the program waits for something (select, poll,
 *     epoll_wait) after that, the input is read from stdin and sent to the
 *     port from inside the program: one UDP datagram, or one TCP connection
 *     that sends it and shuts its writing side. The program then finds it
 *     through its own event loop and recvfrom()/accept()/read(), exactly as
 *     it would a packet from the network.
 *   - The next wait that finds nothing ready means the program has dealt
 *     with the input and gone idle: the rest of the run is stopped (see
 *     fz_finish) and it exits 0, which ends the run for AFL. A crash on the
 *     way is a crash.
 *
 * The waits themselves go straight to the kernel (this library replaces the
 * libc functions, so it can't call them). 32-bit MIPS (o32), ARM and x86-64.
 */
#if defined(SYS_BIND) && ((defined(__mips__) && !defined(__mips_n64) && !defined(__mips_n32)) \
                          || defined(__arm__) || defined(__x86_64__))
#  if defined(__mips__)
#    define SYS_SELECT 4142                  /* _newselect */
#    define SYS_POLL 4188
#    define SYS_EPOLL_WAIT 4250
#    define SYS_LISTEN 4174
#    define SYS_GETDENTS64 4219
#    define SYS_GETTIMEOFDAY 4078
#    define SYS_CLOCK_GETTIME 4263
#    define SYS_SYSINFO 4116
#  elif defined(__arm__)
#    define SYS_SELECT 142
#    define SYS_POLL 168
#    define SYS_EPOLL_WAIT 252
#    define SYS_LISTEN 284
#    define SYS_GETDENTS64 217
#    define SYS_GETTIMEOFDAY 78
#    define SYS_CLOCK_GETTIME 263
#    define SYS_SYSINFO 116
#  else
#    define SYS_SELECT 23
#    define SYS_POLL 7
#    define SYS_EPOLL_WAIT 232
#    define SYS_LISTEN 50
#    define SYS_GETDENTS64 217
#    define SYS_GETTIMEOFDAY 96
#    define SYS_CLOCK_GETTIME 228
#    define SYS_SYSINFO 99
#  endif

/* Up to 6 arguments; returns -errno on failure. */
static long raw_sys6(long nr, long a, long b, long c, long d, long e, long f) {
#if defined(__mips__)
    register long v0 __asm__("$2") = nr;
    register long a0 __asm__("$4") = a;
    register long a1 __asm__("$5") = b;
    register long a2 __asm__("$6") = c;
    register long a3 __asm__("$7") = d;
    __asm__ volatile(".set noreorder\n\t"
                     "addiu $sp, $sp, -32\n\t"
                     "sw %[e], 16($sp)\n\t"
                     "sw %[f], 20($sp)\n\t"
                     "syscall\n\t"
                     "addiu $sp, $sp, 32\n\t"
                     ".set reorder"
                     : "+r"(v0), "+r"(a3)
                     : "r"(a0), "r"(a1), "r"(a2), [e] "r"(e), [f] "r"(f)
                     : "$1", "$3", "$8", "$9", "$10", "$11", "$12", "$13", "$14", "$15",
                       "$24", "$25", "hi", "lo", "memory");
    return a3 ? -v0 : v0;
#elif defined(__arm__)
    register long r0 __asm__("r0") = a;
    register long r1 __asm__("r1") = b;
    register long r2 __asm__("r2") = c;
    register long r3 __asm__("r3") = d;
    register long r4 __asm__("r4") = e;
    register long r5 __asm__("r5") = f;
    register long r7 __asm__("r7") = nr;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5), "r"(r7)
                     : "memory");
    return r0;
#else
    register long r10 __asm__("r10") = d;
    register long r8 __asm__("r8") = e;
    register long r9 __asm__("r9") = f;
    long ret;
    __asm__ volatile("syscall" : "=a"(ret)
                     : "a"(nr), "D"(a), "S"(b), "d"(c), "r"(r10), "r"(r8), "r"(r9)
                     : "rcx", "r11", "memory");
    return ret;
#endif
}

static long set_errno(long r) {
    if (r < 0 && r > -4096) {
        if (__errno_location) *__errno_location() = (int)-r;
        return -1;
    }
    return r;
}

int socket(int, int, int);
int connect(int, const void *, socklen_t);
ssize_t sendto(int, const void *, size_t, int, const void *, socklen_t);
int shutdown(int, int);
int getsockname(int, void *, socklen_t *);
int getsockopt(int, int, int, void *, socklen_t *);
int kill(int, int);
int getpid(void);
int fcntl(int, int, ...);
ssize_t readlink(const char *, char *, size_t);
void _exit(int) __attribute__((noreturn));

#if defined(__mips__)
#  define SOCK_STREAM_ 2                        /* MIPS swaps these two */
#  define SOCK_DGRAM_ 1
#  define SOL_SOCKET_ 0xffff
#  define SO_TYPE_ 0x1008
#else
#  define SOCK_STREAM_ 1
#  define SOCK_DGRAM_ 2
#  define SOL_SOCKET_ 1
#  define SO_TYPE_ 3
#endif

/* The port each input is sent FROM: fixed, so the daemon sees the same
 * sender every run (see fz_send). Nothing listens on it. */
#define FZ_SRCPORT 51001

static int fz_on = -1, fz_port, fz_tcp, fz_fd = -1, fz_sent;
static int fz_in = 0;                 /* the input: stdin as it was at load time */
static int fz_top = -1, fz_forksrv;   /* the run's first process; AFL's fork server? */
static unsigned long long fz_since;   /* its start time */
static char fz_ns[64];                /* its user namespace */

static void put_str(char **p, const char *s) { while (*s) *(*p)++ = *s++; }

/* "/proc/PID<tail>" */
static void proc_path(char *buf, int pid, const char *tail) {
    char *p = buf;
    put_str(&p, "/proc/"); put_num(&p, (unsigned)pid); put_str(&p, tail);
    *p = 0;
}

/* Parent and start time of a process, from /proc/PID/task/PID/stat. (Not
 * /proc/PID/stat: QEMU answers that one itself for its own process, with
 * most fields 0.) */
static int stat_of(int pid, int *ppid, unsigned long long *start) {
    char tail[32], *p = tail, path[64], st[512];
    put_str(&p, "/task/"); put_num(&p, (unsigned)pid); put_str(&p, "/stat"); *p = 0;
    proc_path(path, pid, tail);
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    ssize_t r = read(fd, st, sizeof st - 1);
    close(fd);
    if (r <= 0) return -1;
    st[r] = 0;
    char *rp = 0;
    for (char *q = st; *q; q++) if (*q == ')') rp = q;  /* the name may hold ')' */
    if (!rp || rp[1] != ' ') return -1;
    char *q = rp + 2;                                   /* field 3, the state */
    for (int f = 3; *q; f++) {
        if (f == 4) *ppid = to_int(q);
        if (f == 22) {
            unsigned long long v = 0;
            while (*q >= '0' && *q <= '9') v = v * 10 + (unsigned)(*q++ - '0');
            *start = v;
            return 0;
        }
        while (*q && *q != ' ') q++;
        if (*q) q++;
    }
    return -1;
}

static ssize_t link_of(int pid, const char *tail, char *buf, size_t n) {
    char path[64];
    proc_path(path, pid, tail);
    ssize_t r = readlink(path, buf, n - 1);
    buf[r > 0 ? r : 0] = 0;
    return r;
}

/* Is that process one of QEMU's, that is, part of the firmware? */
static int is_qemu(int pid) {
    char exe[256];
    if (link_of(pid, "/exe", exe, sizeof exe) <= 0) return 0;
    const char *b = exe;
    for (const char *q = exe; *q; q++) if (*q == '/') b = q + 1;
    for (; *b; b++) if (b[0] == 'q' && b[1] == 'e' && b[2] == 'm' && b[3] == 'u') return 1;
    return 0;
}

/* Which process is the top of this run. re-emu names it: in the environment
 * for --fuzz-net, and under AFL also in the fuzzing process's own
 * /.re-emu/env, as programs started with an empty environment (a web
 * server's CGI) need it too. Its start time and user namespace are read
 * now, while it's surely there. */
static void fz_top_init(void) {
    static int done;
    if (done) return;
    done = 1;
    const char *t = cfg("RE_EMU_FZ_TOP");
    if (!t || !*t) return;
    fz_top = to_int(t);
    fz_forksrv = cfg("RE_EMU_FZ_FORKSRV") != 0;
    int pp;
    if (stat_of(fz_top, &pp, &fz_since) != 0 || link_of(fz_top, "/ns/user", fz_ns, sizeof fz_ns) <= 0)
        fz_top = -1;
}

/* Runs as the library loads, in the program's first process: under AFL that
 * is the fork server, before it starts forking runs. */
static void fz_init(void) {
    if (fz_on >= 0) return;
    fz_on = 0;
    fz_top_init();
    const char *v = cfg("RE_EMU_FUZZ_NET");
    if (!v || !*v) return;
    if (v[0] == 't' && v[1] == 'c' && v[2] == 'p' && v[3] == ':') fz_tcp = 1;
    else if (!(v[0] == 'u' && v[1] == 'd' && v[2] == 'p' && v[3] == ':')) return;
    fz_port = to_int(v + 4);
    fz_on = fz_port > 0;
    if (!fz_on) return;
    /* No top named (a program that empties the environment, outside AFL):
     * this process is its own. */
    if (fz_top < 0) {
        int pp;
        fz_top = getpid();
        if (stat_of(fz_top, &pp, &fz_since) != 0) fz_since = 0;
        link_of(fz_top, "/ns/user", fz_ns, sizeof fz_ns);
    }
    /* Keep a copy of stdin: a daemon that detaches points its stdin at
     * /dev/null before it reads anything. (Close-on-exec: each program
     * keeps its own.) */
    int d = fcntl(0, 0 /* F_DUPFD */, 500);
    if (d >= 0) { fcntl(d, 2 /* F_SETFD */, 1 /* FD_CLOEXEC */); fz_in = d; }
}

/* Every process in the run's user namespace started with it or after, but
 * the top: pid, parent, start time. */
#define FZ_MAX 4096
static int pid_[FZ_MAX], ppid_[FZ_MAX];
static unsigned long long start_[FZ_MAX];
static int fz_scan(void) {
    int n = 0;
    int dfd = open("/proc", O_RDONLY);
    static char dbuf[8192];
    long got;
    while (dfd >= 0 && (got = raw_sys3(SYS_GETDENTS64, dfd, dbuf, sizeof dbuf)) > 0) {
        for (long off = 0; off < got; ) {
            unsigned short reclen = *(unsigned short *)(dbuf + off + 16);
            const char *name = dbuf + off + 19;
            off += reclen;
            if (name[0] < '0' || name[0] > '9' || n >= FZ_MAX) continue;
            int pid = to_int(name), ppid = 0;
            unsigned long long start = 0;
            if (pid == fz_top) continue;
            if (stat_of(pid, &ppid, &start) != 0 || start < fz_since) continue;
            char ns[64];
            if (link_of(pid, "/ns/user", ns, sizeof ns) <= 0 || !seq(ns, fz_ns)) continue;
            pid_[n] = pid; ppid_[n] = ppid; start_[n] = start; n++;
        }
    }
    if (dfd >= 0) close(dfd);
    return n;
}

/* Under AFL: the run, the fork server's newest child (index into the scan). */
static int fz_run(int n) {
    int run = -1;
    for (int i = 0; i < n; i++)
        if (ppid_[i] == fz_top && (run < 0 || start_[i] >= start_[run])) run = i;
    return run;
}

/* The run is over: stop the rest of it, then end cleanly.
 *
 * "The rest of it" is every QEMU process in the run's user namespace that
 * started with the run or after it. Not just this process's descendants: a
 * daemon that forks twice (as daemon() does) leaves a grandchild whose
 * parent has exited, so the kernel hands it to init and no parent link
 * leads back here. Under AFL such a process would also keep AFL's pipes
 * open, and AFL would wait for it forever.
 *
 * Under AFL the run starts when the fork server forks it: the newest child
 * of the fork server. (AFL_ENTRYPOINT can put the fork server well into the
 * program, after it has started helpers of its own; those are older and
 * stay.) That process is left to exit by itself, as killing it would read
 * as a crash. */
static void fz_finish(void) {
    int me = getpid();
    int n = fz_scan();
    unsigned long long since = fz_since;
    int run = fz_forksrv ? fz_run(n) : -1;
    if (run >= 0) since = start_[run];
    for (int i = 0; i < n; i++)
        if (i != run && pid_[i] != me && start_[i] >= since && is_qemu(pid_[i])) kill(pid_[i], 9);
    _exit(0);
}

/* A command injection under AFL: abort the run (SIGABRT), which AFL counts
 * as a crash and keeps the input for. The run is the fork server's newest
 * child, however far down this process is. */
static void inject_crash(void) {
    fz_init();
    if (!fz_forksrv || fz_top < 0) return;
    int run = fz_run(fz_scan());
    if (run >= 0) kill(pid_[run], 6);
}

/* Read AFL's input from stdin and send it to the fuzzed port. */
static void fz_send(void) {
    static unsigned char in[65536];
    size_t n = 0;
    ssize_t r;
    int src = fz_in;
    r = read(src, in, sizeof in);
    if (r < 0 && src != 0) r = read(src = 0, in, sizeof in);  /* its copy was closed */
    if (r > 0) n = (size_t)r;
    while (r > 0 && n < sizeof in && (r = read(src, in + n, sizeof in - n)) > 0) n += (size_t)r;
    unsigned char to[128];
    socklen_t tl = sizeof to;
    if (getsockname(fz_fd, to, &tl) != 0) return;
    unsigned family = *(unsigned short *)to;
    if (family == 2) {                                   /* AF_INET: 0.0.0.0 -> 127.0.0.1 */
        if (!to[4] && !to[5] && !to[6] && !to[7]) { to[4] = 127; to[7] = 1; }
    } else if (family == 10) {                           /* AF_INET6: :: -> ::1 */
        int any = 1;
        for (int i = 8; i < 24; i++) if (to[i]) any = 0;
        if (any) to[23] = 1;
    } else {
        return;
    }
    int s = socket(family, fz_tcp ? SOCK_STREAM_ : SOCK_DGRAM_, 0);
    if (s < 0) return;
    /* Send from a fixed port. Left to the kernel it is a fresh ephemeral port
     * every run, and a daemon that keeps or echoes the sender's address sees
     * two bytes of its input change for reasons the fuzzer knows nothing
     * about: tdpServer files the port in its client table, formats it into
     * strings and replies to it, which AFL reads as instability. The bind
     * goes straight to the kernel, so this library's own bind() does not see
     * it and cannot mistake this socket for the one under test. A port that
     * is already taken is not worth failing over - send from any port then.
     */
    unsigned char me_[128];
    for (socklen_t i = 0; i < tl && i < sizeof me_; i++) me_[i] = to[i];
    me_[2] = (unsigned char)((FZ_SRCPORT >> 8) & 0xff);
    me_[3] = (unsigned char)(FZ_SRCPORT & 0xff);
    raw_sys3(SYS_BIND, s, me_, (long)tl);
    if (fz_tcp) {
        if (connect(s, to, tl) != 0) return;
        for (size_t done = 0; done < n; ) {
            ssize_t w = write(s, in + done, n - done);
            if (w <= 0) break;
            done += (size_t)w;
        }
        shutdown(s, 1);                                  /* SHUT_WR: "that's all" */
    } else {
        sendto(s, in, n, 0, to, tl);
    }
}

/* Called before every wait. Returns 1 when the caller should only look
 * (timeout 0) and end the run if nothing is ready. */
static int fz_before_wait(void) {
    fz_init();
    if (!fz_on || fz_fd < 0) return 0;
    if (!fz_sent) {
        fz_sent = 1;
        fz_send();
        return 0;
    }
    return 1;
}

int bind(int fd, const void *addr, socklen_t len) {
    int r = bind_rewrite(fd, addr, len);
    fz_init();
    if (r == 0 && fz_on && fz_fd < 0 && addr && len >= 4) {
        const unsigned char *in = addr;
        unsigned port = in[2] << 8 | in[3];
        int type = 0;
        socklen_t tl = sizeof type;
        getsockopt(fd, SOL_SOCKET_, SO_TYPE_, &type, &tl);
        if (port == (unsigned)fz_port && type == (fz_tcp ? SOCK_STREAM_ : SOCK_DGRAM_))
            fz_fd = fd;
    }
    return r;
}

int listen(int fd, int backlog) {
    return (int)set_errno(raw_sys3(SYS_LISTEN, fd, (const void *)(long)backlog, 0));
}

int select(int nfds, void *rd, void *wr, void *ex, void *tv) {
    ld_tick();
    if (fz_before_wait()) {
        long zero[2] = { 0, 0 };
        long r = set_errno(raw_sys6(SYS_SELECT, nfds, (long)rd, (long)wr, (long)ex, (long)zero, 0));
        if (r == 0) fz_finish();
        return (int)r;
    }
    return (int)set_errno(raw_sys6(SYS_SELECT, nfds, (long)rd, (long)wr, (long)ex, (long)tv, 0));
}

int poll(void *fds, unsigned long nfds, int timeout) {
    ld_tick();
    if (fz_before_wait()) {
        long r = set_errno(raw_sys3(SYS_POLL, (long)fds, (const void *)nfds, 0));
        if (r == 0) fz_finish();
        return (int)r;
    }
    return (int)set_errno(raw_sys3(SYS_POLL, (long)fds, (const void *)nfds, timeout));
}

int epoll_wait(int epfd, void *events, int maxevents, int timeout) {
    ld_tick();
    if (fz_before_wait()) {
        long r = set_errno(raw_sys6(SYS_EPOLL_WAIT, epfd, (long)events, maxevents, 0, 0, 0));
        if (r == 0) fz_finish();
        return (int)r;
    }
    return (int)set_errno(raw_sys6(SYS_EPOLL_WAIT, epfd, (long)events, maxevents, timeout, 0, 0));
}

/* -- Fuzzing: a clock that stands still -------------------------------------
 *
 * A daemon that timestamps its own bookkeeping reads a different clock on
 * every run, so one input takes different branches from one run to the next.
 * AFL calls that instability: its "stability" figure drops well below 100%,
 * its feedback turns to noise, and it saves crashes that the input alone
 * does not reproduce. tdpServer is one of these - every pass of its packet
 * loop takes sysinfo().uptime and ages its client table against it.
 *
 * So while RE_EMU_FUZZ_NET is set, every clock the program can read stands
 * still: the same wall clock and the same uptime for every run. Without it
 * these are plain pass-throughs to the kernel.
 *
 * select() and poll() timeouts are the kernel's own and are not affected, so
 * event loops still tick. A program that waits for the clock to move would
 * spin forever; AFL reports that as a timeout on that input.
 */
#define FZ_WALL 1700000000L                      /* 2023-11-14 22:13:20 UTC */
#define FZ_UPTIME 3600L                          /* an hour, every run */

struct fz_timeval { long tv_sec; long tv_usec; };
struct fz_timespec { long tv_sec; long tv_nsec; };

static int fz_pinned(void) { fz_init(); return fz_on > 0; }

/* CLOCK_REALTIME, _COARSE and _ALARM read the wall clock; everything else
 * (MONOTONIC, _RAW, _COARSE, BOOTTIME ...) counts from boot. */
static int fz_is_wall(long id) { return id == 0 || id == 5 || id == 8; }

long time(long *t) {
    ld_tick();
    long now;
    if (fz_pinned()) {
        now = FZ_WALL;
    } else {
        struct fz_timeval tv = { 0, 0 };
        if (set_errno(raw_sys6(SYS_GETTIMEOFDAY, (long)&tv, 0, 0, 0, 0, 0)) != 0) return -1;
        now = tv.tv_sec;
    }
    if (t) *t = now;
    return now;
}

int gettimeofday(void *tv, void *tz) {
    ld_tick();
    if (!fz_pinned())
        return (int)set_errno(raw_sys6(SYS_GETTIMEOFDAY, (long)tv, (long)tz, 0, 0, 0, 0));
    if (tv) {
        struct fz_timeval *t = tv;
        t->tv_sec = FZ_WALL;
        t->tv_usec = 0;
    }
    return 0;
}

int clock_gettime(long id, void *ts) {
    ld_tick();
    if (!fz_pinned())
        return (int)set_errno(raw_sys6(SYS_CLOCK_GETTIME, id, (long)ts, 0, 0, 0, 0));
    if (ts) {
        struct fz_timespec *t = ts;
        t->tv_sec = fz_is_wall(id) ? FZ_WALL : FZ_UPTIME;
        t->tv_nsec = 0;
    }
    return 0;
}

/* The kernel fills the struct; only uptime is replaced - it is the first
 * field, a long, on every ABI - so the memory and load figures stay real. */
int sysinfo(void *info) {
    long r = set_errno(raw_sys6(SYS_SYSINFO, (long)info, 0, 0, 0, 0, 0));
    if (r == 0 && info && fz_pinned()) *(long *)info = FZ_UPTIME;
    return (int)r;
}

static void fz_at_load(void) { fz_init(); }
#elif defined(SYS_BIND)
int bind(int fd, const void *addr, socklen_t len) { return bind_rewrite(fd, addr, len); }
static void fz_at_load(void) {}
static void inject_crash(void) {}
#else
static void fz_at_load(void) {}
static void inject_crash(void) {}
#endif


/* -- Every program the firmware starts -------------------------------------
 *
 * Each one loads this library (preloaded, or as the libc stand-in), so its
 * DT_INIT sees each one's command line, /proc/self/cmdline as QEMU gives it.
 * That includes the "sh -c COMMAND" that system() and popen() run, which is
 * where router web interfaces turn input into commands. Three uses:
 *
 *   RE_EMU_EXEC_LOG=FILE    one line per program: pid, parent, command line.
 *   RE_EMU_INJECT_MARK=WORD a command injection test. WORD (re-emu uses
 *                           "reemuinj") run as a command (a shell's -c
 *                           string with it where a command goes, after ; |
 *                           & ` $( or a newline, outside quotes; or a
 *                           program by that name) is an injection: marked
 *                           "!!" in the log and, under AFL, the run is
 *                           aborted so AFL keeps the input as a crash. WORD
 *                           only in arguments is marked "!".
 *   RE_EMU_GDB_EXEC=NAME    the first program by that name (or path) waits
 *                           for gdb: it starts itself again with QEMU_GDB
 *                           set, so QEMU stops before its first instruction
 *                           (on /.re-emu/sock/gdb-exec.sock; re-emu offers
 *                           it on 127.0.0.1).
 */
int getpid(void);
int getppid(void);
ssize_t readlink(const char *, char *, size_t);
extern char **environ __attribute__((weak));

static void put_u(char **p, unsigned n) {
    char t[12]; int i = 0;
    do { t[i++] = '0' + n % 10; n /= 10; } while (n);
    while (i) *(*p)++ = t[--i];
}

#if defined(__mips__)
#  define O_EXCL_ 0x0400
#else
#  define O_EXCL_ 0200
#endif

static const char *base_of(const char *p) {
    const char *b = p;
    for (; *p; p++) if (*p == '/') b = p + 1;
    return b;
}

static int has_at(const char *s, size_t i, size_t n, const char *m, size_t ml) {
    if (i + ml > n) return 0;
    for (size_t k = 0; k < ml; k++) if (s[i + k] != m[k]) return 0;
    return 1;
}

static int contains(const char *s, size_t n, const char *m) {
    size_t ml = slen(m);
    for (size_t i = 0; i + ml <= n; i++) if (has_at(s, i, n, m, ml)) return 1;
    return 0;
}

/* Is M somewhere a shell would run it as a command? */
static int as_command(const char *s, size_t n, const char *m) {
    size_t ml = slen(m);
    int sq = 0, dq = 0;
    for (size_t i = 0; i < n; i++) {
        char c = s[i];
        if (!sq && c == '\\') { i++; continue; }
        if (!dq && c == '\'') { sq = !sq; continue; }
        if (!sq && c == '"') { dq = !dq; continue; }
        if (sq || !has_at(s, i, n, m, ml)) continue;
        size_t j = i;
        while (j > 0 && (s[j - 1] == ' ' || s[j - 1] == '\t')) j--;
        char p = j ? s[j - 1] : 0;
        /* an escaped one (echo x\; WORD) separates nothing: an ordinary character */
        size_t bs = 0;
        while (j >= 2 + bs && s[j - 2 - bs] == '\\') bs++;
        if (bs & 1) p = 'x';
        if (p == '`' || (p == '(' && j >= 2 && s[j - 2] == '$')) return 1;
        if (!dq && (!p || p == ';' || p == '|' || p == '&' || p == '\n' || p == '(' || p == '{'))
            return 1;
    }
    return 0;
}

/* 2: runs the marker as a command; 1: the marker is only in arguments. */
static int inject_kind(char **av, int ac, const char *m) {
    if (!ac) return 0;
    if (seq(base_of(av[0]), m)) return 2;
    const char *b = base_of(av[0]);
    int shell = seq(b, "sh") || seq(b, "ash") || seq(b, "bash") || seq(b, "dash") || seq(b, "hush")
                || (seq(b, "busybox") && ac > 1 && (seq(av[1], "sh") || seq(av[1], "ash")));
    int seen = 0;
    for (int i = 1; i < ac; i++) {
        size_t n = slen(av[i]);
        if (shell && av[i - 1][0] == '-' && contains(av[i - 1], slen(av[i - 1]), "c")
            && av[i - 1][1] != '-' && as_command(av[i], n, m))
            return 2;
        if (contains(av[i], n, m)) seen = 1;
    }
    return seen;
}

static void put_arg(char **p, char *end, const char *a) {
    int plain = *a != 0;
    for (const char *q = a; *q; q++) {
        char c = *q;
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')
              || c == '_' || c == '.' || c == '/' || c == ':' || c == '=' || c == '@'
              || c == '%' || c == '+' || c == ',' || c == '-')) plain = 0;
    }
    if (!plain && *p < end) *(*p)++ = '\'';
    for (const char *q = a; *q && *p < end - 4; q++) {
        unsigned char c = (unsigned char)*q;
        if (c == '\'') { *(*p)++ = '\''; *(*p)++ = '\\'; *(*p)++ = '\''; *(*p)++ = '\''; }
        else if (c == '\n') { *(*p)++ = '\\'; *(*p)++ = 'n'; }
        else if (c < 0x20 || c >= 0x7f) *(*p)++ = '?';
        else *(*p)++ = (char)c;
    }
    if (!plain && *p < end) *(*p)++ = '\'';
}

static void ms_exec_json(char **av, int ac, int kind);

static void gdb_exec(char **av, int ac) {
    const char *want = cfg("RE_EMU_GDB_EXEC");
    if (!want || !*want || !ac || getenv("RE_EMU_GDB_DONE")) return;
    const char *main_pid = getenv("RE_EMU_MAIN");          /* not the one re-emu ran */
    if (main_pid && to_int(main_pid) == getpid()) return;
#if defined(SYS_BIND) && defined(SYS_EXECVE)
    char exe[256];
    ssize_t r = readlink("/proc/self/exe", exe, sizeof exe - 1);
    exe[r > 0 ? r : 0] = 0;
    if (!exe[0] && av[0][0] == '/') {
        size_t i = 0;
        for (; av[0][i] && i < sizeof exe - 1; i++) exe[i] = av[0][i];
        exe[i] = 0;
    }
    if (!exe[0]) return;
    if (!(seq(exe, want) || seq(base_of(exe), want) || seq(av[0], want) || seq(base_of(av[0]), want)))
        return;
    /* Only the first one: later ones run as usual. */
    int c = open("/.re-emu/sock/gdb-exec.claim", O_WRONLY | O_CREAT | O_EXCL_, 0644);
    if (c < 0) return;
    write(c, exe, slen(exe));
    write(c, "\n", 1);
    close(c);
    static char *nenv[1024], *nav[256];
    int k = 0;
    for (char **e = &environ ? environ : 0; e && *e && k < 1020; e++)
        if (!has_at(*e, 0, slen(*e), "QEMU_GDB=", 9)) nenv[k++] = *e;
    nenv[k++] = "QEMU_GDB=/.re-emu/sock/gdb-exec.sock";
    nenv[k++] = "RE_EMU_GDB_DONE=1";
    nenv[k] = 0;
    int i = 0;
    for (; i < ac && i < 255; i++) nav[i] = av[i];
    nav[i] = 0;
    say("[re-emu] ");
    say(exe);
    say(": waiting for gdb (re-emu --gdb-exec)\n");
    raw_sys3(SYS_EXECVE, (long)exe, nav, (long)nenv);
    /* exec failed: carry on without the debugger */
#else
    (void)av;
#endif
}

static void exec_seen(void) {
    const char *log = cfg("RE_EMU_EXEC_LOG"), *mark = cfg("RE_EMU_INJECT_MARK");
    const char *gdb = cfg("RE_EMU_GDB_EXEC");
    const char *js = cfg("RE_EMU_EXEC_JSON");
    if ((!log || !*log) && (!mark || !*mark) && (!gdb || !*gdb) && (!js || !*js)) return;
    static char cmd[4096];
    static char *av[256];
    int fd = open("/proc/self/cmdline", O_RDONLY);
    if (fd < 0) return;
    ssize_t n = read(fd, cmd, sizeof cmd - 1);
    close(fd);
    if (n <= 0) return;
    cmd[n] = 0;
    int ac = 0;
    for (ssize_t i = 0; i < n && ac < 255; ) {
        av[ac++] = cmd + i;
        while (i < n && cmd[i]) i++;
        i++;
    }
    av[ac] = 0;
    gdb_exec(av, ac);                       /* comes back only when it isn't the one */
    int kind = mark && *mark ? inject_kind(av, ac, mark) : 0;
    if (log && *log) {
        static char line[2048];
        char *p = line, *end = line + sizeof line - 2;
        if (kind == 2) { const char *t = "!! "; while (*t) *p++ = *t++; }
        else if (kind == 1) { const char *t = "!  "; while (*t) *p++ = *t++; }
        put_u(&p, (unsigned)getpid()); *p++ = ' ';
        put_u(&p, (unsigned)getppid());
        for (int i = 0; i < ac && p < end - 8; i++) { *p++ = ' '; put_arg(&p, end, av[i]); }
        *p++ = '\n';
        int lf = open(log, O_WRONLY | O_APPEND | O_CREAT, 0644);
        if (lf >= 0) { write(lf, line, p - line); close(lf); }
    }
    ms_exec_json(av, ac, kind);
    if (kind == 2) inject_crash();
}


/* -- Staying in the programs this one starts ---------------------------------
 *
 * Where this library comes in through LD_PRELOAD, it is in a program only as
 * long as LD_PRELOAD is in its environment, and web servers start their CGI
 * programs with an environment of their own making (uhttpd, busybox httpd,
 * "env -i"): the library was gone from exactly the programs that take the
 * request's input. So the exec functions are this library's: an environment
 * without LD_PRELOAD gets it back, as it was when this program started. One
 * that names another library is left as it is, and so is everything where
 * the library came in another way (as the libc stand-in: nothing to keep).
 * The library's own settings need no such care: programs without them read
 * /.re-emu/env (see cfg). execvp and execlp search PATH here, as libc does. */
#if defined(SYS_BIND) && defined(SYS_EXECVE)
static char ex_self[192];             /* "LD_PRELOAD=/.re-emu/preload.so", or empty */

static void ex_at_load(void) {
    const char *v = getenv("LD_PRELOAD");
    if (!v || !contains(v, slen(v), "/.re-emu/")) return;
    size_t n = slen(v);
    if (n + 12 > sizeof ex_self) return;
    char *p = ex_self;
    for (const char *s = "LD_PRELOAD="; *s; ) *p++ = *s++;
    for (size_t i = 0; i < n; i++) *p++ = v[i];
    *p = 0;
}

/* execve, straight to the kernel; -errno on failure. */
static long ex_raw(const char *path, char *const argv[], char *const envp[]) {
    if (ex_self[0]) {
        size_t n = 0;
        int has = 0;
        for (; envp && envp[n]; n++) if (has_at(envp[n], 0, slen(envp[n]), "LD_PRELOAD=", 11)) has = 1;
        if (!has && n < 4096) {
            char *nenv[n + 2];
            for (size_t i = 0; i < n; i++) nenv[i] = envp[i];
            nenv[n] = ex_self;
            nenv[n + 1] = 0;
            return raw_sys3(SYS_EXECVE, (long)path, argv, (long)nenv);
        }
    }
    return raw_sys3(SYS_EXECVE, (long)path, argv, (long)envp);
}

static int ex_fail(long r) {
    if (__errno_location) *__errno_location() = (int)-r;
    return -1;
}

/* A file the kernel won't run as it is (no #! line): a shell script, as
 * execvp has always taken it. */
static long ex_script(const char *path, char *const argv[], char *const envp[]) {
    char *nav[258];
    int n = 0;
    nav[n++] = "/bin/sh";
    nav[n++] = (char *)path;
    for (int i = 1; argv && argv[0] && argv[i] && n < 256; i++) nav[n++] = argv[i];
    nav[n] = 0;
    return ex_raw("/bin/sh", nav, envp);
}

static long ex_search(const char *file, char *const argv[], char *const envp[]) {
    if (!file || !*file) return -2;                         /* ENOENT */
    int slash = 0;
    for (const char *s = file; *s; s++) if (*s == '/') slash = 1;
    if (slash) {
        long r = ex_raw(file, argv, envp);
        return r == -8 ? ex_script(file, argv, envp) : r;   /* ENOEXEC */
    }
    const char *path = getenv("PATH");
    if (!path) path = "/usr/local/bin:/bin:/usr/bin";
    size_t fl = slen(file);
    int denied = 0;
    for (const char *d = path; ; ) {
        const char *e = d;
        while (*e && *e != ':') e++;
        size_t dl = (size_t)(e - d);
        char buf[1024];
        if (dl + fl + 2 <= sizeof buf) {
            char *p = buf;
            for (size_t i = 0; i < dl; i++) *p++ = d[i];
            if (dl) *p++ = '/';                             /* an empty entry: this folder */
            for (size_t i = 0; i <= fl; i++) *p++ = file[i];
            long r = ex_raw(buf, argv, envp);
            if (r == -8) r = ex_script(buf, argv, envp);
            if (r == -13) denied = 1;                       /* EACCES: remembered, and on */
            else if (r != -2 && r != -20) return r;         /* not ENOENT, ENOTDIR: that's the answer */
        }
        if (!*e) break;
        d = e + 1;
    }
    return denied ? -13 : -2;
}

int execve(const char *path, char *const argv[], char *const envp[]) {
    return ex_fail(ex_raw(path, argv, envp));
}
int execv(const char *path, char *const argv[]) {
    return ex_fail(ex_raw(path, argv, &environ ? environ : 0));
}
int execvpe(const char *file, char *const argv[], char *const envp[]) {
    return ex_fail(ex_search(file, argv, envp));
}
int execvp(const char *file, char *const argv[]) {
    return ex_fail(ex_search(file, argv, &environ ? environ : 0));
}
/* The list forms: the arguments up to the null one, then (execle) the environment. */
#define EX_LIST(av, n, first, ap)                                        \
    char *av[258];                                                       \
    int n = 0;                                                           \
    av[n++] = (char *)(first);                                           \
    while (av[n - 1] && n < 257) av[n++] = __builtin_va_arg(ap, char *); \
    av[n < 257 ? n : 257] = 0
int execl(const char *path, const char *arg, ...) {
    __builtin_va_list ap; __builtin_va_start(ap, arg);
    EX_LIST(av, n, arg, ap);
    __builtin_va_end(ap);
    return ex_fail(ex_raw(path, av, &environ ? environ : 0));
}
int execlp(const char *file, const char *arg, ...) {
    __builtin_va_list ap; __builtin_va_start(ap, arg);
    EX_LIST(av, n, arg, ap);
    __builtin_va_end(ap);
    return ex_fail(ex_search(file, av, &environ ? environ : 0));
}
int execle(const char *path, const char *arg, ...) {
    __builtin_va_list ap; __builtin_va_start(ap, arg);
    EX_LIST(av, n, arg, ap);
    char **envp = av[n - 1] ? 0 : __builtin_va_arg(ap, char **);
    __builtin_va_end(ap);
    return ex_fail(ex_raw(path, av, envp));
}
#else
static void ex_at_load(void) {}
#endif


/* -- Memory safety: crash reports, and --malloc-guard -----------------------
 *
 * Crash report (RE_EMU_TRIAGE=1: re-emu sets it except while fuzzing, where
 * AFL makes thousands of crashes and keeps the inputs anyway). All QEMU says
 * of a crash is "uncaught target signal 11"; everything else had to be found
 * by hand. So on a fatal signal (SIGSEGV, SIGBUS, SIGILL, SIGFPE, SIGABRT) a
 * handler here writes, to stderr and to RE_EMU_CRASH_DIR/crash-PID-SIG.txt:
 *   - the signal and the faulting address, and what that address is in: a
 *     --malloc-guard allocation (how far past or before it, where it was
 *     made and freed), the heap, a stack, a mapped file, or nothing;
 *   - the faulting PC as module+offset (from /proc/self/maps, which QEMU
 *     gives in the program's own addresses), the line to take to Ghidra;
 *   - the registers, and a backtrace, best effort (see ms_backtrace);
 *   - with --malloc-guard, the last allocator operations.
 * Then the signal is raised again with its default action, so the program
 * dies exactly as it would have: same exit status, same QEMU message, still
 * a crash to a fuzzer. A program that installs its own handler for these
 * signals replaces this one (it runs at load, before the program's code).
 *
 * --malloc-guard (this file built with -DRE_EMU_MALLOC_GUARD, which re-emu
 * uses only with the option: without it nothing here replaces malloc). A
 * heap overflow corrupts whatever happens to lie after the block, so whether
 * it crashes, and where, depends on the heap's layout: a length that doesn't
 * crash isn't a length that's safe. Here every allocation gets mappings of
 * its own, its last byte flush against a PROT_NONE page, so the first byte
 * too far faults at the instruction that writes it, every time.
 *   - Alignment: a block is aligned to the largest power of two dividing
 *     its size, up to malloc's usual 8 (16 on 64-bit): that keeps the end
 *     flush for every size (malloc(13) ends at the guard, as does
 *     malloc(1)). C sizes of structures are multiples of their alignment,
 *     so that is enough for them; code that puts wider values in an odd-
 *     sized block (a header plus a string in one malloc, as libubox's
 *     calloc_a does) then gets a misaligned pointer. On 32-bit MIPS that's
 *     a SIGBUS the device's kernel would have fixed up, and the handler
 *     here does the same (ms_fixup); elsewhere the crash report says when
 *     that's the likely cause, and align:8 trades exactness for alignment.
 *   - underflow: the guard page goes before the block instead, which is
 *     then page-aligned (a block can't be flush against both).
 *   - free() makes the block PROT_NONE instead of unmapping it, so a use
 *     after free faults too. The last N freed blocks (quarantine:N, default
 *     256, and at most 64 MB of them) stay like that; older ones are
 *     unmapped, and their addresses may be reused.
 *   - A double free, or realloc of a freed block, is reported and aborts.
 *   - history:N (default 32, at most 1024): how many recent malloc/free
 *     operations, with their call sites, the crash report lists.
 * Blocks that libc made by itself (none, for uClibc and glibc, which call
 * malloc through their own symbol tables) are left to libc's free and
 * realloc, found in its dynamic symbol table: there is no dlsym() to ask
 * (old uClibc keeps it in libdl). The allocator never calls libc's malloc:
 * everything is mmap and mprotect, straight to the kernel.
 * Costs: two pages of address space and two kernel calls per allocation.
 * 32-bit MIPS (o32), ARM, AArch64 and x86-64.
 */
#if defined(SYS_BIND) && ((defined(__mips__) && !defined(__mips_n64) && !defined(__mips_n32)) \
                          || defined(__arm__) || defined(__aarch64__) || defined(__x86_64__))
#  if defined(__mips__)
#    define MS_MMAP 4210                     /* mmap2 */
#    define MS_MUNMAP 4091
#    define MS_MPROTECT 4125
#    define MS_SIGACTION 4194
#    define MS_SIGALTSTACK 4206
#    define MS_KILL 4037
#    define MS_GETPID 4020
#    define MS_YIELD 4162
#    define MS_GETTID 4222
#    define MS_MINCORE 4217
#    define MS_ANON 0x800
#    define MS_SIGBUS 10
#    define MS_SA_SIGINFO 8
#    define MS_O_TRUNC 0x0200
#  elif defined(__arm__)
#    define MS_MMAP 192                      /* mmap2 */
#    define MS_MUNMAP 91
#    define MS_MPROTECT 125
#    define MS_SIGACTION 174
#    define MS_SIGALTSTACK 186
#    define MS_KILL 37
#    define MS_GETPID 20
#    define MS_YIELD 158
#    define MS_GETTID 224
#    define MS_MINCORE 219
#  elif defined(__aarch64__)
#    define MS_MMAP 222
#    define MS_MUNMAP 215
#    define MS_MPROTECT 226
#    define MS_SIGACTION 134
#    define MS_SIGALTSTACK 132
#    define MS_KILL 129
#    define MS_GETPID 172
#    define MS_YIELD 124
#    define MS_GETTID 178
#    define MS_MINCORE 232
#  else
#    define MS_MMAP 9
#    define MS_MUNMAP 11
#    define MS_MPROTECT 10
#    define MS_SIGACTION 13
#    define MS_SIGALTSTACK 131
#    define MS_KILL 62
#    define MS_GETPID 39
#    define MS_YIELD 24
#    define MS_GETTID 186
#    define MS_MINCORE 27
#  endif
#  ifndef MS_ANON
#    define MS_ANON 0x20
#    define MS_SIGBUS 7
#    define MS_SA_SIGINFO 4
#    define MS_O_TRUNC 01000
#  endif
#define MS_PG 4096UL
#define MS_SA_ONSTACK   0x08000000u
#define MS_SA_RESTORER  0x04000000u
#define MS_SA_NODEFER   0x40000000u

/* Up to 6 arguments, straight to the kernel; returns -errno on failure. */
static long ms_sys(long nr, long a, long b, long c, long d, long e, long f) {
#if defined(__mips__)
    register long v0 __asm__("$2") = nr;
    register long a0 __asm__("$4") = a;
    register long a1 __asm__("$5") = b;
    register long a2 __asm__("$6") = c;
    register long a3 __asm__("$7") = d;
    __asm__ volatile(".set noreorder\n\t"
                     "addiu $sp, $sp, -32\n\t"
                     "sw %[e], 16($sp)\n\t"
                     "sw %[f], 20($sp)\n\t"
                     "syscall\n\t"
                     "addiu $sp, $sp, 32\n\t"
                     ".set reorder"
                     : "+r"(v0), "+r"(a3)
                     : "r"(a0), "r"(a1), "r"(a2), [e] "r"(e), [f] "r"(f)
                     : "$1", "$3", "$8", "$9", "$10", "$11", "$12", "$13", "$14", "$15",
                       "$24", "$25", "hi", "lo", "memory");
    return a3 ? -v0 : v0;
#elif defined(__arm__)
    register long r0 __asm__("r0") = a;
    register long r1 __asm__("r1") = b;
    register long r2 __asm__("r2") = c;
    register long r3 __asm__("r3") = d;
    register long r4 __asm__("r4") = e;
    register long r5 __asm__("r5") = f;
    register long r7 __asm__("r7") = nr;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5), "r"(r7)
                     : "memory");
    return r0;
#elif defined(__aarch64__)
    register long x0 __asm__("x0") = a;
    register long x1 __asm__("x1") = b;
    register long x2 __asm__("x2") = c;
    register long x3 __asm__("x3") = d;
    register long x4 __asm__("x4") = e;
    register long x5 __asm__("x5") = f;
    register long x8 __asm__("x8") = nr;
    __asm__ volatile("svc 0" : "+r"(x0) : "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5), "r"(x8)
                     : "memory");
    return x0;
#else
    register long r10 __asm__("r10") = d;
    register long r8 __asm__("r8") = e;
    register long r9 __asm__("r9") = f;
    long ret;
    __asm__ volatile("syscall" : "=a"(ret)
                     : "a"(nr), "D"(a), "S"(b), "d"(c), "r"(r10), "r"(r8), "r"(r9)
                     : "rcx", "r11", "memory");
    return ret;
#endif
}

static void *ms_map(unsigned long len, long prot) {
    long r = ms_sys(MS_MMAP, 0, (long)len, prot, 2 /* MAP_PRIVATE */ | MS_ANON, -1, 0);
    return r < 0 && r > -4096 ? 0 : (void *)r;
}

/* -- The report's text -- */
static char ms_ob[49152];
static unsigned ms_on;
static void o_c(char c) { if (ms_on < sizeof ms_ob - 1) ms_ob[ms_on++] = c; }
static void o_s(const char *s) { while (*s) o_c(*s++); }
static void o_hex(unsigned long v, int width) {
    char t[20];
    int i = 0;
    do { t[i++] = "0123456789abcdef"[v & 15]; v >>= 4; } while (v || i < width);
    while (i) o_c(t[--i]);
}
static void o_x(unsigned long v) { o_s("0x"); o_hex(v, 1); }
static void o_d(long v) {
    char t[24];
    int i = 0;
    unsigned long u = v < 0 ? -(unsigned long)v : (unsigned long)v;
    if (v < 0) o_c('-');
    do { t[i++] = (char)('0' + u % 10); u /= 10; } while (u);
    while (i) o_c(t[--i]);
}

/* -- The program's memory, from /proc/self/maps -- */
struct ms_region { unsigned long lo, hi; char perm[5]; char name[100]; };
#define MS_NREG 1024
static struct ms_region ms_mt[MS_NREG];
static int ms_nmt;

static unsigned long ms_hexin(const char **p) {
    unsigned long v = 0;
    for (;; (*p)++) {
        char c = **p;
        if (c >= '0' && c <= '9') v = v << 4 | (unsigned long)(c - '0');
        else if (c >= 'a' && c <= 'f') v = v << 4 | (unsigned long)(c - 'a' + 10);
        else return v;
    }
}

/* Keeps every named mapping (files, [heap], [stack]) and the anonymous ones
 * holding one of the KEEP addresses; with guarded allocations there are far
 * too many anonymous ones to keep them all. */
static void ms_region_line(const char *p, const unsigned long *keep, int nkeep) {
    if (ms_nmt >= MS_NREG) return;
    unsigned long lo = ms_hexin(&p);
    if (*p++ != '-') return;
    unsigned long hi = ms_hexin(&p);
    if (*p++ != ' ') return;
    char perm[5];
    for (int i = 0; i < 4; i++) { if (!*p) return; perm[i] = *p++; }
    perm[4] = 0;
    for (int f = 0; f < 3; f++) { while (*p == ' ') p++; while (*p && *p != ' ') p++; }
    while (*p == ' ') p++;
    int want = *p != 0;
    for (int k = 0; k < nkeep && !want; k++) if (keep[k] >= lo && keep[k] < hi) want = 1;
    if (!want) return;
    struct ms_region *m = &ms_mt[ms_nmt++];
    m->lo = lo; m->hi = hi;
    for (int i = 0; i < 5; i++) m->perm[i] = perm[i];
    unsigned i = 0;
    for (; p[i] && i < sizeof m->name - 1; i++) m->name[i] = p[i];
    m->name[i] = 0;
}

static void ms_regions(const unsigned long *keep, int nkeep) {
    static char buf[4096], line[512];
    unsigned ll = 0;
    ms_nmt = 0;
    int fd = open("/proc/self/maps", O_RDONLY);
    if (fd < 0) return;
    ssize_t n;
    while ((n = read(fd, buf, sizeof buf)) > 0) {
        for (ssize_t i = 0; i < n; i++) {
            if (buf[i] != '\n') { if (ll < sizeof line - 1) line[ll++] = buf[i]; continue; }
            line[ll] = 0;
            ll = 0;
            ms_region_line(line, keep, nkeep);
        }
    }
    close(fd);
}

static int ms_find(unsigned long a) {
    for (int i = 0; i < ms_nmt; i++) if (a >= ms_mt[i].lo && a < ms_mt[i].hi) return i;
    return -1;
}

static int ms_readable(unsigned long a, unsigned long n) {
    int i = ms_find(a);
    return i >= 0 && ms_mt[i].perm[0] == 'r' && a + n <= ms_mt[i].hi && a + n > a;
}

/* Where a file is loaded: its lowest mapping. */
static unsigned long ms_base(int i) {
    unsigned long b = ms_mt[i].lo;
    if (ms_mt[i].name[0] != '/') return b;
    for (int k = 0; k < ms_nmt; k++)
        if (ms_mt[k].lo < b && seq(ms_mt[k].name, ms_mt[i].name)) b = ms_mt[k].lo;
    return b;
}

/* A program linked at fixed addresses (ET_EXEC): Ghidra shows them as they
 * are, so its addresses are given as they are too. */
static int ms_fixed(unsigned long b) {
    if (!ms_readable(b, 18)) return 0;
    const unsigned char *h = (const unsigned char *)b;
    if (h[0] != 0x7f || h[1] != 'E' || h[2] != 'L' || h[3] != 'F') return 0;
    unsigned t = h[5] == 1 ? (unsigned)(h[16] | h[17] << 8) : (unsigned)(h[16] << 8 | h[17]);
    return t == 2;
}

/* "libfoo.so+0x1c90", "httpd 0x0040aef4", "[stack]+0x..." */
static void o_loc(unsigned long a) {
    int i = ms_find(a);
    if (i < 0) { o_s("(nothing mapped)"); return; }
    const char *nm = ms_mt[i].name;
    if (!nm[0]) { o_s("(anonymous memory)"); return; }
    if (nm[0] != '/') { o_s(nm); o_c('+'); o_x(a - ms_mt[i].lo); return; }
    unsigned long b = ms_base(i);
    static int me = -2;
    if (me == -2) me = ms_find((unsigned long)&o_loc);
    if (me >= 0 && seq(nm, ms_mt[me].name)) {
        /* this library, maybe mounted over the firmware's libc (the stand-in) */
        o_s("re-emu-preload+"); o_x(a - b);
        return;
    }
    o_s(base_of(nm));
    if (ms_fixed(b)) { o_c(' '); o_x(a); }
    else { o_c('+'); o_x(a - b); }
}

__attribute__((unused)) static unsigned long long ms_u64(const unsigned char *p) {
    unsigned long long v;
    unsigned char *d = (unsigned char *)&v;
    for (int i = 0; i < 8; i++) d[i] = p[i];
    return v;
}
static unsigned long ms_ul(const unsigned char *p) {
    unsigned long v;
    unsigned char *d = (unsigned char *)&v;
    for (unsigned i = 0; i < sizeof v; i++) d[i] = p[i];
    return v;
}

/* Registers, from the signal's ucontext (the kernel's layout, which QEMU
 * reproduces for the program). */
#if defined(__mips__)
static const char ms_rnames[] = "zero at v0 v1 a0 a1 a2 a3 t0 t1 t2 t3 t4 t5 t6 t7 s0 s1 s2 s3 "
                                "s4 s5 s6 s7 t8 t9 k0 k1 gp sp s8 ra pc hi lo";
#  define MS_NR 35
#  define MS_PC 32
#  define MS_SP 29
static void ms_regs(const unsigned char *uc, unsigned long *r) {
    /* uc_flags, uc_link, uc_stack (12), pad: sigcontext at 24; sc_pc at +8,
     * sc_regs[32] (64-bit each) at +16, sc_mdhi/sc_mdlo at +552/+560 */
    for (int i = 0; i < 32; i++) r[i] = (unsigned long)ms_u64(uc + 40 + 8 * i);
    r[32] = (unsigned long)ms_u64(uc + 32);
    r[33] = (unsigned long)ms_u64(uc + 576);
    r[34] = (unsigned long)ms_u64(uc + 584);
}
#elif defined(__arm__)
static const char ms_rnames[] = "r0 r1 r2 r3 r4 r5 r6 r7 r8 r9 r10 fp ip sp lr pc cpsr";
#  define MS_NR 17
#  define MS_PC 15
#  define MS_SP 13
static void ms_regs(const unsigned char *uc, unsigned long *r) {
    /* uc_flags, uc_link, uc_stack (12): sigcontext at 20, arm_r0 at +12 */
    for (int i = 0; i < 17; i++) r[i] = ms_ul(uc + 32 + 4 * i);
}
#elif defined(__aarch64__)
static const char ms_rnames[] = "x0 x1 x2 x3 x4 x5 x6 x7 x8 x9 x10 x11 x12 x13 x14 x15 x16 x17 x18 "
                                "x19 x20 x21 x22 x23 x24 x25 x26 x27 x28 fp lr sp pc";
#  define MS_NR 33
#  define MS_PC 32
#  define MS_SP 31
static void ms_regs(const unsigned char *uc, unsigned long *r) {
    /* uc_flags, uc_link, uc_stack (24), uc_sigmask (128): sigcontext at
     * 176 (16-aligned): fault_address, regs[31], sp, pc */
    for (int i = 0; i < 31; i++) r[i] = ms_ul(uc + 184 + 8 * i);
    r[31] = ms_ul(uc + 432);
    r[32] = ms_ul(uc + 440);
}
#else
static const char ms_rnames[] = "r8 r9 r10 r11 r12 r13 r14 r15 rdi rsi rbp rbx rdx rax rcx rsp rip";
#  define MS_NR 17
#  define MS_PC 16
#  define MS_SP 15
static void ms_regs(const unsigned char *uc, unsigned long *r) {
    /* uc_flags, uc_link, uc_stack (24): gregs at 40 */
    for (int i = 0; i < 17; i++) r[i] = ms_ul(uc + 40 + 8 * i);
}
#endif

static void o_regs(const unsigned long *r) {
    const char *n = ms_rnames;
    o_s("    registers:");
    for (int i = 0; i < MS_NR; i++) {
        if (i % 4 == 0) o_s("\n     ");
        o_c(' ');
        int w = 0;
        while (*n == ' ') n++;
        while (*n && *n != ' ') { o_c(*n++); w++; }
        while (w++ < 5) o_c(' ');
        o_hex(r[i], (int)sizeof(long) * 2);
    }
    o_c('\n');
}

static void o_frame(int d, unsigned long pc) {
    o_s("      #"); o_d(d); o_s(d < 10 ? "  " : " ");
    o_x(pc); o_s("  "); o_loc(pc); o_c('\n');
}

__attribute__((unused)) static int ms_code(unsigned long a) {
    int i = ms_find(a);
    return i >= 0 && ms_mt[i].perm[2] == 'x' && ms_mt[i].name[0];
}

/* Backtrace, best effort.
 * MIPS has no frame pointers to follow, so this does what the Linux kernel
 * does for its own MIPS backtraces: from each PC, look back for the
 * function's "addiu sp, sp, -N" (its frame size), and from there forward
 * for "sw ra, M(sp)" (where the return address went). A function that
 * hasn't saved ra yet (a leaf, like memcpy) still has it in the register.
 * Code built some other way (MIPS16, frames over 32 KB) stops it early.
 * AArch64 follows the frame-pointer chain. Elsewhere it's a stack scan:
 * words on the stack that point into code, return addresses among them,
 * stale ones too. */
static void ms_backtrace(const unsigned long *r) {
#if defined(__mips__)
    o_s("    backtrace (worked out from MIPS function prologues; best effort):\n");
    unsigned long pc = r[MS_PC], sp = r[MS_SP], ra = r[31];
    for (int d = 0; d < 24; d++) {
        o_frame(d, pc);
        if (!ms_code(pc)) break;
        unsigned long a = pc & ~3UL, start = 0;
        long fsize = -1;
        for (int k = 0; k < 16384 && ms_readable(a, 4); k++, a -= 4) {
            unsigned in = *(const unsigned *)a;
            if ((in & 0xffff8000u) == 0x27bd8000u) { fsize = 0x10000 - (long)(in & 0xffff); start = a; break; }
            /* the end of the function before: this one never moved sp. Only
             * where it can be a leaf (the faulting one): elsewhere a "jr ra"
             * is as likely an early return. */
            if (d == 0 && in == 0x03e00008u && a != (pc & ~3UL)) { fsize = 0; start = a + 8; break; }
        }
        if (fsize < 0) break;
        long raoff = -1;
        if (start >= pc) fsize = 0;          /* stopped before its own prologue ran */
        for (unsigned long b = start; b < pc && b < start + 1024 && ms_readable(b, 4); b += 4) {
            unsigned in = *(const unsigned *)b;
            if ((in & 0xffff0000u) == 0xafbf0000u) { raoff = in & 0xffff; break; }
        }
        unsigned long nra;
        if (raoff >= 0) {
            if (!ms_readable(sp + (unsigned long)raoff, 4)) break;
            nra = *(const unsigned *)(sp + (unsigned long)raoff);
        } else if (d == 0) {
            nra = ra;
        } else {
            break;
        }
        if (nra < 8 || nra - 8 == pc) break;
        sp += (unsigned long)fsize;
        pc = nra - 8;                        /* the call (jal/jalr), before its delay slot */
    }
#elif defined(__aarch64__)
    o_s("    backtrace (frame pointers; best effort):\n");
    o_frame(0, r[MS_PC]);
    unsigned long fp = r[29];
    for (int d = 1; d < 24 && fp && ms_readable(fp, 16); d++) {
        unsigned long lr = *(const unsigned long *)(fp + 8);
        if (lr < 4) break;
        o_frame(d, lr - 4);
        unsigned long nfp = *(const unsigned long *)fp;
        if (nfp <= fp) break;
        fp = nfp;
    }
#else
    o_s("    backtrace: words on the stack that point into code (a scan, not an unwind:\n"
        "    return addresses are among them, and stale ones too):\n");
    o_frame(0, r[MS_PC]);
    unsigned long sp = r[MS_SP];
    int d = 1;
    for (unsigned long a = sp; d < 24 && a < sp + 4096 && ms_readable(a, sizeof(long)); a += sizeof(long)) {
        unsigned long v = *(const unsigned long *)a;
        if (ms_code(v)) o_frame(d++, v);
    }
#endif
}

/* A symbol from a loaded object's dynamic symbol table, read in memory:
 * there is no dlsym() to ask (old uClibc keeps it in libdl). */
/* The in-memory address of the ELF object at BASE's dynamic section, and
 * its load bias; 0 if it has none. */
static unsigned long ms_dynamic(unsigned long base, unsigned long *biasp) {
    const unsigned char *h = (const unsigned char *)base;
    if (!ms_readable(base, 64) || h[0] != 0x7f || h[1] != 'E' || h[2] != 'L' || h[3] != 'F'
        || h[4] != (sizeof(long) == 8 ? 2 : 1)) return 0;
    unsigned long phoff;
    unsigned phent, phnum;
    if (sizeof(long) == 8) {
        phoff = *(const unsigned long *)(h + 32);
        phent = *(const unsigned short *)(h + 54); phnum = *(const unsigned short *)(h + 56);
    } else {
        phoff = *(const unsigned *)(h + 28);
        phent = *(const unsigned short *)(h + 42); phnum = *(const unsigned short *)(h + 44);
    }
    unsigned long bias = ~0UL, dynv = 0;
    for (unsigned k = 0; k < phnum; k++) {
        unsigned long ph = base + phoff + (unsigned long)k * phent;
        if (!ms_readable(ph, phent)) return 0;
        unsigned type = *(const unsigned *)ph;
        unsigned long vaddr = sizeof(long) == 8 ? *(const unsigned long *)(ph + 16)
                                                : *(const unsigned *)(ph + 8);
        if (type == 1 && bias == ~0UL) bias = base - (vaddr & ~(MS_PG - 1));
        if (type == 2) dynv = vaddr;
    }
    if (bias == ~0UL || !dynv) return 0;
    *biasp = bias;
    return bias + dynv;
}

static unsigned long ms_dlsym(unsigned long base, const char *want) {
    unsigned long bias, dyn = ms_dynamic(base, &bias);
    if (!dyn) return 0;
    unsigned long strtab = 0, symtab = 0, hash = 0, gnuhash = 0, versym = 0, old = 0;
    for (unsigned long d = dyn; ms_readable(d, 2 * sizeof(long)); d += 2 * sizeof(long)) {
        long tag = *(const long *)d;
        unsigned long v = *(const unsigned long *)(d + sizeof(long));
        if (!tag) break;
        if (v && v < base) v += bias;     /* glibc's loader relocates these in place */
        if (tag == 5) strtab = v;
        else if (tag == 6) symtab = v;
        else if (tag == 4) hash = v;
        else if (tag == 0x6ffffef5L) gnuhash = v;
        else if (tag == 0x6ffffff0L) versym = v;
    }
    if (!strtab || !symtab) return 0;
    unsigned long count = 0;
    if (hash && ms_readable(hash, 8)) {
        count = ((const unsigned *)hash)[1];
    } else if (gnuhash && ms_readable(gnuhash, 16)) {
        const unsigned *g = (const unsigned *)gnuhash;
        unsigned nbk = g[0], symoff = g[1], bloom = g[2];
        const unsigned *bk = (const unsigned *)(gnuhash + 16 + (unsigned long)bloom * sizeof(long));
        if (!ms_readable((unsigned long)bk, (unsigned long)nbk * 4)) return 0;
        unsigned max = 0;
        for (unsigned i = 0; i < nbk; i++) if (bk[i] > max) max = bk[i];
        if (max < symoff) {
            count = symoff;
        } else {
            const unsigned *chain = bk + nbk;
            while (ms_readable((unsigned long)&chain[max - symoff], 4) && !(chain[max - symoff] & 1)) max++;
            count = max + 1UL;
        }
    }
    unsigned long esz = sizeof(long) == 8 ? 24 : 16;
    for (unsigned long s = 1; s < count; s++) {
        unsigned long e = symtab + s * esz;
        if (!ms_readable(e, esz)) break;
        unsigned name = *(const unsigned *)e;
        unsigned long value;
        unsigned char info;
        unsigned short shndx;
        if (sizeof(long) == 8) {
            info = *(const unsigned char *)(e + 4); shndx = *(const unsigned short *)(e + 6);
            value = *(const unsigned long *)(e + 8);
        } else {
            value = *(const unsigned *)(e + 4); info = *(const unsigned char *)(e + 12);
            shndx = *(const unsigned short *)(e + 14);
        }
        if (!shndx || !value || ((info & 15) != 2 && (info & 15) != 10)) continue;
        if (!ms_readable(strtab + name, 1)) continue;
        if (!seq((const char *)(strtab + name), want)) continue;
        /* glibc keeps old versions of some functions under the same name
         * (fopen@GLIBC_2.0 beside fopen@@GLIBC_2.1, with another FILE):
         * hidden in the version table. The current one is the one wanted. */
        if (versym && ms_readable(versym + s * 2, 2) && (*(const unsigned short *)(versym + s * 2) & 0x8000)) {
            if (!old) old = value + bias;
            continue;
        }
        return value + bias;
    }
    return old;
}

static int ms_libc_name(const char *n) {
    return contains(n, slen(n), "libc") || contains(n, slen(n), "uClibc") || contains(n, slen(n), "musl");
}

/* NAME from libc (else any object), never from this library itself. */
static unsigned long ms_libc_sym(const char *name) {
    ms_regions(0, 0);
    int me = ms_find((unsigned long)&ms_libc_sym);
    for (int pass = 0; pass < 2; pass++)
        for (int i = 0; i < ms_nmt; i++) {
            const char *n = ms_mt[i].name;
            if (n[0] != '/' || (me >= 0 && seq(n, ms_mt[me].name)) || ms_base(i) != ms_mt[i].lo) continue;
            if (!pass && !ms_libc_name(n)) continue;
            unsigned long f = ms_dlsym(ms_mt[i].lo, name);
            if (f) return f;
        }
    return 0;
}

#ifdef RE_EMU_MALLOC_GUARD
/* -- The guarded allocator (see the top of this section) -- */
struct ms_rec {
    unsigned long ptr, size, base, len, site, fsite;
    int next, state;                     /* state: 0 unused, 1 live, 2 freed */
    int next2;                           /* in ms_bk2, by the page ptr is in */
};
struct ms_op { unsigned long ptr, size, site; int op; };
static struct ms_rec *ms_r;
static int ms_rcap, ms_rused, ms_rfree = -1, ms_count;
static int *ms_bk, *ms_bk2;              /* by ptr; by ptr's page (for ms_block_at) */
static unsigned ms_nb;
static int *ms_q, ms_qcap, ms_qhead, ms_qlen;
static unsigned long ms_qbytes;
#define MS_QBYTES (64UL << 20)
static struct ms_op ms_hist[1024];
static int ms_hcap = 32, ms_hpos;
static unsigned ms_hcount;
static int ms_mode, ms_ready;            /* mode: 0 guard after, 1 before (underflow) */
static unsigned long ms_force;           /* align:N */
static volatile int ms_lk;
static const char *ms_why;               /* a misuse the allocator caught itself */
static unsigned long ms_why_ptr, ms_why_site;
#define MS_MAXA (2 * sizeof(long))

static void ms_lock(void) {
    for (;;) {
#if defined(__arm__)
        /* the kernel's cmpxchg helper: works on every ARM, ARMv4 too */
        typedef int (*kc_t)(int, int, volatile int *);
        if (((kc_t)0xffff0fc0UL)(0, 1, &ms_lk) == 0) return;
#else
        if (__sync_lock_test_and_set(&ms_lk, 1) == 0) return;
#endif
        ms_sys(MS_YIELD, 0, 0, 0, 0, 0, 0);
    }
}
static void ms_unlock(void) {
#if defined(__arm__)
    __asm__ volatile("" ::: "memory");
    ms_lk = 0;
#else
    __sync_lock_release(&ms_lk);
#endif
}

static void ms_errno(int e) { if (__errno_location) *__errno_location() = e; }

static void ms_init(void) {
    ms_ready = 1;
    int quar = 256;
    const char *s = cfg("RE_EMU_MALLOC_GUARD");
    for (const char *p = s ? s : ""; *p; ) {
        const char *t = p;
        while (*p && *p != ',') p++;
        size_t n = (size_t)(p - t);
        if (*p) p++;
        if (n == 9 && has_at(t, 0, n, "underflow", 9)) ms_mode = 1;
        else if (n > 11 && has_at(t, 0, n, "quarantine:", 11)) quar = to_int(t + 11);
        else if (n > 8 && has_at(t, 0, n, "history:", 8)) ms_hcap = to_int(t + 8);
        else if (n > 6 && has_at(t, 0, n, "align:", 6)) ms_force = (unsigned long)to_int(t + 6);
    }
    if (quar < 0) quar = 0;
    if (quar > 65536) quar = 65536;
    if (ms_hcap < 0) ms_hcap = 0;
    if (ms_hcap > 1024) ms_hcap = 1024;
    if (ms_force & (ms_force - 1) || ms_force > MS_PG) ms_force = 0;
    ms_rcap = 4096;
    ms_r = ms_map(sizeof(struct ms_rec) * (unsigned long)ms_rcap, 3);
    ms_nb = 4096;
    ms_bk = ms_map(sizeof(int) * ms_nb, 3);
    ms_bk2 = ms_map(sizeof(int) * ms_nb, 3);
    if (!ms_bk2) ms_bk = 0;
    if (ms_bk) for (unsigned i = 0; i < ms_nb; i++) ms_bk[i] = ms_bk2[i] = -1;
    ms_qcap = quar;
    ms_q = quar ? ms_map(sizeof(int) * (unsigned long)quar, 3) : 0;
    if (!ms_q) ms_qcap = 0;
}

static unsigned ms_h(unsigned long p, unsigned nb) {
    return (unsigned)((p >> 3) * 2654435761u) & (nb - 1);
}

static int ms_lookup(unsigned long p) {
    if (!ms_bk) return -1;
    for (int i = ms_bk[ms_h(p, ms_nb)]; i >= 0; i = ms_r[i].next)
        if (ms_r[i].ptr == p) return i;
    return -1;
}

static unsigned ms_h2(unsigned long p, unsigned nb) {
    return (unsigned)((p >> 12) * 2654435761u) & (nb - 1);
}

static void ms_link(int i) {
    unsigned h = ms_h(ms_r[i].ptr, ms_nb);
    ms_r[i].next = ms_bk[h];
    ms_bk[h] = i;
    h = ms_h2(ms_r[i].ptr, ms_nb);
    ms_r[i].next2 = ms_bk2[h];
    ms_bk2[h] = i;
}

static void ms_unlink(int i) {
    int *pp = &ms_bk[ms_h(ms_r[i].ptr, ms_nb)];
    while (*pp >= 0 && *pp != i) pp = &ms_r[*pp].next;
    if (*pp == i) *pp = ms_r[i].next;
    pp = &ms_bk2[ms_h2(ms_r[i].ptr, ms_nb)];
    while (*pp >= 0 && *pp != i) pp = &ms_r[*pp].next2;
    if (*pp == i) *pp = ms_r[i].next2;
}

/* The block (live or freed) whose mapping holds A: its start is at most 64
 * KB before A, which covers the small blocks misaligned accesses go to. */
__attribute__((unused)) static int ms_block_at(unsigned long a) {
    if (!ms_bk2) return -1;
    for (unsigned long k = 0; k <= 16 && k * MS_PG <= a; k++) {
        unsigned long pg = (a & ~(MS_PG - 1)) - k * MS_PG;
        for (int i = ms_bk2[ms_h2(pg, ms_nb)]; i >= 0; i = ms_r[i].next2)
            if (ms_r[i].state && a >= ms_r[i].base && a < ms_r[i].base + ms_r[i].len) return i;
    }
    return -1;
}

static void ms_copy(void *to, const void *from, unsigned long n) {
    unsigned char *d = to;
    const unsigned char *s = from;
    while (n--) *d++ = *s++;
}

static int ms_newrec(void) {
    if (ms_rfree >= 0) { int i = ms_rfree; ms_rfree = ms_r[i].next; return i; }
    if (ms_rused == ms_rcap) {
        unsigned long old = sizeof(struct ms_rec) * (unsigned long)ms_rcap;
        struct ms_rec *n = ms_map(old * 2, 3);
        if (!n) return -1;
        ms_copy(n, ms_r, old);
        ms_sys(MS_MUNMAP, (long)ms_r, (long)old, 0, 0, 0, 0);
        ms_r = n;
        ms_rcap *= 2;
    }
    return ms_rused++;
}

static void ms_grow_buckets(void) {
    unsigned nb = ms_nb * 2;
    int *bk = ms_map(sizeof(int) * nb, 3), *bk2 = bk ? ms_map(sizeof(int) * nb, 3) : 0;
    if (!bk2) {                           /* longer chains, still correct */
        if (bk) ms_sys(MS_MUNMAP, (long)bk, (long)(sizeof(int) * nb), 0, 0, 0, 0);
        return;
    }
    for (unsigned i = 0; i < nb; i++) bk[i] = bk2[i] = -1;
    ms_sys(MS_MUNMAP, (long)ms_bk, (long)(sizeof(int) * ms_nb), 0, 0, 0, 0);
    ms_sys(MS_MUNMAP, (long)ms_bk2, (long)(sizeof(int) * ms_nb), 0, 0, 0, 0);
    ms_bk = bk;
    ms_bk2 = bk2;
    ms_nb = nb;
    for (int i = 0; i < ms_rused; i++) if (ms_r[i].state) ms_link(i);
}

static void ms_note(int op, unsigned long p, unsigned long n, unsigned long site) {
    if (!ms_hcap) return;
    struct ms_op *o = &ms_hist[ms_hpos];
    o->op = op; o->ptr = p; o->size = n; o->site = site;
    if (++ms_hpos == ms_hcap) ms_hpos = 0;          /* no %: ARMv4 has no divide */
    ms_hcount++;
}

static void ms_release(int i) {
    ms_sys(MS_MUNMAP, (long)ms_r[i].base, (long)ms_r[i].len, 0, 0, 0, 0);
    ms_unlink(i);
    ms_r[i].state = 0;
    ms_r[i].next = ms_rfree;
    ms_rfree = i;
    ms_count--;
}

static void *ms_alloc(unsigned long size, unsigned long align, int op, unsigned long site) {
    if (size > (~0UL >> 2)) { ms_errno(12); return 0; }
    ms_lock();
    if (!ms_ready) ms_init();
    unsigned long a = align;
    if (!a) {
        a = ms_force;
        if (!a) { a = MS_MAXA; while (a > 1 && (size & (a - 1))) a >>= 1; }
    } else if (ms_force > a) {
        a = ms_force;
    }
    unsigned long need = size + (a > MS_PG ? a : 0);
    unsigned long dp = (need + MS_PG - 1) & ~(MS_PG - 1);
    if (ms_mode && !dp) dp = MS_PG;
    unsigned long len = dp + MS_PG;
    char *b = ms_r && ms_bk ? ms_map(len, 3) : 0;
    int i = b ? ms_newrec() : -1;
    if (i < 0) {
        if (b) ms_sys(MS_MUNMAP, (long)b, (long)len, 0, 0, 0, 0);
        ms_unlock();
        ms_errno(12);
        return 0;
    }
    unsigned long ptr;
    if (!ms_mode) {
        unsigned long g = (unsigned long)b + dp;
        ms_sys(MS_MPROTECT, (long)g, (long)MS_PG, 0, 0, 0, 0);
        ptr = (g - size) & ~(a - 1);
    } else {
        ms_sys(MS_MPROTECT, (long)b, (long)MS_PG, 0, 0, 0, 0);
        ptr = ((unsigned long)b + MS_PG + a - 1) & ~(a - 1);
    }
    struct ms_rec *r = &ms_r[i];
    r->ptr = ptr; r->size = size; r->base = (unsigned long)b; r->len = len;
    r->site = site; r->fsite = 0; r->state = 1;
    ms_link(i);
    if (++ms_count > (int)ms_nb) ms_grow_buckets();
    ms_note(op, ptr, size, site);
    ms_unlock();
    return (void *)ptr;
}

static void ms_misuse(const char *what, unsigned long p, unsigned long site) {
    ms_why = what; ms_why_ptr = p; ms_why_site = site;
    say("[re-emu] malloc-guard: ");
    say(what);
    say(": aborting\n");
    ms_sys(MS_KILL, ms_sys(MS_GETPID, 0, 0, 0, 0, 0, 0), 6, 0, 0, 0, 0);
}

/* Is anything mapped at P? A block that has left the quarantine is unmapped,
 * and so is most of what a wild pointer points at: freeing that is the
 * program's bug, to be reported here, not handed to libc's free to crash
 * on. (mincore says ENOMEM for an address with nothing mapped; any other
 * answer, "no such call" too, counts as mapped.) */
static int ms_mapped(unsigned long p) {
    unsigned char v;
    return ms_sys(MS_MINCORE, (long)(p & ~(MS_PG - 1)), (long)MS_PG, (long)&v, 0, 0, 0) != -12;
}
#define MS_NOT_ALLOCATED "memory that isn't allocated (a block freed long ago, or a wild pointer)"
/* ... and an address inside one of the guard's own mappings that isn't a
 * block's start is no block of libc's either: the memory of a block freed
 * long ago, since given to another, or a pointer into the middle of one. */
#define MS_NOT_A_BLOCK "an address that isn't a block's start (a block freed long ago, its memory reused; or a pointer into one)"

typedef void (*ms_free_t)(void *);
typedef void *(*ms_realloc_t)(void *, size_t);
static ms_free_t ms_real_free;
static ms_realloc_t ms_real_realloc;
static int ms_real_done;

static void ms_find_real(void) {
    ms_real_done = 1;
    unsigned long f = ms_libc_sym("free"), r = ms_libc_sym("realloc");
    if (f && r) { ms_real_free = (ms_free_t)f; ms_real_realloc = (ms_realloc_t)r; }
}

static void ms_free(void *p, unsigned long site) {
    if (!p) return;
    ms_lock();
    if (!ms_ready) ms_init();
    int i = ms_lookup((unsigned long)p);
    if (i >= 0 && ms_r[i].state == 1) {
        struct ms_rec *r = &ms_r[i];
        ms_sys(MS_MPROTECT, (long)r->base, (long)r->len, 0, 0, 0, 0);
        r->state = 2;
        r->fsite = site;
        ms_note('f', r->ptr, r->size, site);
        if (!ms_qcap) {
            ms_release(i);
        } else {
            if (ms_qlen == ms_qcap) {
                int o = ms_q[ms_qhead];
                if (++ms_qhead == ms_qcap) ms_qhead = 0; ms_qlen--; ms_qbytes -= ms_r[o].len;
                ms_release(o);
            }
            int t = ms_qhead + ms_qlen;
            ms_q[t >= ms_qcap ? t - ms_qcap : t] = i;
            ms_qlen++;
            ms_qbytes += r->len;
            while (ms_qbytes > MS_QBYTES && ms_qlen > 1) {
                int o = ms_q[ms_qhead];
                if (++ms_qhead == ms_qcap) ms_qhead = 0; ms_qlen--; ms_qbytes -= ms_r[o].len;
                ms_release(o);
            }
        }
        ms_unlock();
        return;
    }
    int inside = i < 0 ? ms_block_at((unsigned long)p) : -1;
    ms_unlock();
    if (i >= 0) { ms_misuse("double free", (unsigned long)p, site); return; }
    if (inside >= 0) { ms_misuse("free of " MS_NOT_A_BLOCK, (unsigned long)p, site); return; }
    if (!ms_mapped((unsigned long)p)) { ms_misuse("free of " MS_NOT_ALLOCATED, (unsigned long)p, site); return; }
    if (!ms_real_done) ms_find_real();
    if (ms_real_free) ms_real_free(p);   /* else: kept, rather than guessing */
}

static void *ms_realloc(void *p, unsigned long n, unsigned long site) {
    if (!p) return ms_alloc(n, 0, 'r', site);
    ms_lock();
    if (!ms_ready) ms_init();
    int i = ms_lookup((unsigned long)p);
    int st = i >= 0 ? ms_r[i].state : 0;
    unsigned long old = i >= 0 ? ms_r[i].size : 0;
    int inside = i < 0 ? ms_block_at((unsigned long)p) : -1;
    ms_unlock();
    if (st == 2) { ms_misuse("realloc of a freed block", (unsigned long)p, site); return 0; }
    if (st == 1) {
        if (!n) { ms_free(p, site); return 0; }
        void *q = ms_alloc(n, 0, 'r', site);
        if (!q) return 0;
        ms_copy(q, p, old < n ? old : n);
        ms_free(p, site);
        return q;
    }
    if (inside >= 0) { ms_misuse("realloc of " MS_NOT_A_BLOCK, (unsigned long)p, site); return 0; }
    if (!ms_mapped((unsigned long)p)) { ms_misuse("realloc of " MS_NOT_ALLOCATED, (unsigned long)p, site); return 0; }
    if (!ms_real_done) ms_find_real();
    if (ms_real_realloc) return ms_real_realloc(p, n);
    ms_misuse("realloc of a block libc made, and libc's realloc can't be found", (unsigned long)p, site);
    return 0;
}

/* The call site: the call instruction itself, as a disassembler shows it,
 * not where the call returns to (on MIPS 8 bytes on, past the delay slot). */
#if defined(__mips__)
#  define MS_SITE ((unsigned long)__builtin_return_address(0) - 8)
#elif defined(__arm__) || defined(__aarch64__)
#  define MS_SITE ((unsigned long)__builtin_return_address(0) - 4)
#else
#  define MS_SITE ((unsigned long)__builtin_return_address(0))     /* x86: just after it */
#endif
void *malloc(size_t n) { return ms_alloc(n, 0, 'm', MS_SITE); }
void *calloc(size_t n, size_t m) {
    if (m && n > ~(size_t)0 / m) { ms_errno(12); return 0; }
    return ms_alloc(n * m, 0, 'c', MS_SITE);            /* fresh mappings are zero */
}
void *realloc(void *p, size_t n) { return ms_realloc(p, n, MS_SITE); }
void free(void *p) { ms_free(p, MS_SITE); }
void cfree(void *p) { ms_free(p, MS_SITE); }
void *memalign(size_t a, size_t n) {
    if (a & (a - 1)) { ms_errno(22); return 0; }
    return ms_alloc(n, a ? a : 1, 'a', MS_SITE);
}
void *aligned_alloc(size_t a, size_t n) {
    if (a & (a - 1)) { ms_errno(22); return 0; }
    return ms_alloc(n, a ? a : 1, 'a', MS_SITE);
}
int posix_memalign(void **pp, size_t a, size_t n) {
    if (!a || (a & (a - 1)) || (a & (sizeof(void *) - 1))) return 22;
    void *p = ms_alloc(n, a, 'a', MS_SITE);
    if (!p) return 12;
    *pp = p;
    return 0;
}
void *valloc(size_t n) { return ms_alloc(n, MS_PG, 'a', MS_SITE); }
void *pvalloc(size_t n) { return ms_alloc((n + MS_PG - 1) & ~(MS_PG - 1), MS_PG, 'a', MS_SITE); }
size_t malloc_usable_size(void *p) {
    ms_lock();
    int i = ms_ready ? ms_lookup((unsigned long)p) : -1;
    size_t n = i >= 0 && ms_r[i].state == 1 ? ms_r[i].size : 0;
    ms_unlock();
    return n;
}
/* Short strings are where off-by-ones live: these come from here too, not
 * from libc's own heap. */
char *strdup(const char *s) {
    size_t n = slen(s);
    char *d = ms_alloc(n + 1, 0, 'm', MS_SITE);
    if (d) ms_copy(d, s, n + 1);
    return d;
}
char *strndup(const char *s, size_t m) {
    size_t n = 0;
    while (n < m && s[n]) n++;
    char *d = ms_alloc(n + 1, 0, 'm', MS_SITE);
    if (d) { ms_copy(d, s, n); d[n] = 0; }
    return d;
}

static const char *ms_opname(int op) {
    return op == 'm' ? "malloc" : op == 'c' ? "calloc" : op == 'r' ? "realloc" : op == 'a' ? "memalign" : "free";
}

static void o_rec(const struct ms_rec *r) {
    o_s("a "); o_d((long)r->size); o_s("-byte allocation at "); o_x(r->ptr);
    o_s(" made at "); o_loc(r->site);
    if (r->state == 2) { o_s(", freed at "); o_loc(r->fsite); }
}

/* What address A is, among the guarded allocations; 0 if none. */
static int o_guarded(unsigned long a, int sig, int code) {
    if (!ms_r) return 0;
    int best = -1, near = 0;
    for (int i = 0; i < ms_rused; i++)
        if (ms_r[i].state && a >= ms_r[i].base && a < ms_r[i].base + ms_r[i].len) { best = i; break; }
    if (best < 0) {                        /* past a block's last page (underflow mode) */
        unsigned long bd = MS_PG;
        for (int i = 0; i < ms_rused; i++) {
            unsigned long end = ms_r[i].ptr + ms_r[i].size;
            if (ms_r[i].state && a >= end && a - end < bd) { bd = a - end; best = i; near = 1; }
        }
    }
    if (best < 0) return 0;
    const struct ms_rec *r = &ms_r[best];
    unsigned long end = r->ptr + r->size;
    if (a >= r->ptr && a < end) {
        o_s("offset +"); o_d((long)(a - r->ptr)); o_s(" inside "); o_rec(r);
        if (r->state == 2) o_s(": a USE AFTER FREE");
        else if (sig == 11)
            o_s(": an access wider than the bytes left in it ran into the guard page past its end");
#if defined(__mips__)
        else if (sig == MS_SIGBUS && code == 1)
            /* the guard's own misalignments were finished in ms_fixup */
            o_s(":\n      misaligned even where malloc usually puts a block; the device's kernel\n"
                "      would finish the access, and --fix-unaligned does that here");
#else
        else if (sig == MS_SIGBUS && code == 1 && (r->ptr & (MS_MAXA - 1))) {
            o_s(".\n      The block is only ");
            unsigned long al = 1;
            while (!(r->ptr & al) && al < MS_MAXA) al <<= 1;
            o_d((long)al);
            o_s("-byte aligned, because --malloc-guard puts its end flush against the\n"
                "      guard: code that keeps wider values in an odd-sized block faults here.\n"
                "      Likely the allocator's doing, not a bug: try --malloc-guard=align:8");
        }
#endif
    } else if (a >= end) {
        if (near) o_s("possibly ");
        o_d((long)(a - end + 1)); o_s(a - end ? " bytes" : " byte");
        o_s(" past the end (offset +"); o_d((long)(a - r->ptr)); o_s(") of "); o_rec(r);
        if (r->state == 2) o_s(" (and freed: also a use after free)");
    } else {
        o_d((long)(r->ptr - a)); o_s(r->ptr - a > 1 ? " bytes" : " byte");
        o_s(" before the start (offset -"); o_d((long)(r->ptr - a)); o_s(") of "); o_rec(r);
        if (r->state == 2) o_s(" (and freed: also a use after free)");
    }
    return 1;
}

static void o_history(void) {
    if (ms_why) {
        o_s("    caught by --malloc-guard: "); o_s(ms_why); o_s(": "); o_x(ms_why_ptr);
        o_s(" at "); o_loc(ms_why_site);
        int i = ms_lookup(ms_why_ptr);
        if (i >= 0) { o_s("\n      it was "); o_rec(&ms_r[i]); }
        o_c('\n');
    }
    if (!ms_hcap || !ms_hcount) return;
    unsigned n = ms_hcount < (unsigned)ms_hcap ? ms_hcount : (unsigned)ms_hcap;
    o_s("    the last "); o_d(n); o_s(" allocator operations, oldest first (--malloc-guard=history:N for more):\n");
    for (unsigned k = 0; k < n; k++) {
        int j = ms_hpos - (int)n + (int)k;
        if (j < 0) j += ms_hcap;
        const struct ms_op *o = &ms_hist[j];
        o_s("      "); o_s(ms_opname(o->op));
        if (o->op == 'f') { o_c('('); o_x(o->ptr); o_s(") of "); o_d((long)o->size); o_s(" bytes"); }
        else { o_c('('); o_d((long)o->size); o_s(") = "); o_x(o->ptr); }
        o_s("  at "); o_loc(o->site); o_c('\n');
    }
}
#else
static int o_guarded(unsigned long a, int sig, int code) { (void)a; (void)sig; (void)code; return 0; }
__attribute__((unused)) static int ms_block_at(unsigned long a) { (void)a; return -1; }
static void o_history(void) {}
#endif

/* -- The report -- */
static const char *ms_signame(int s) {
    return s == 11 ? "SIGSEGV" : s == MS_SIGBUS ? "SIGBUS" : s == 4 ? "SIGILL" : s == 8 ? "SIGFPE"
         : s == 6 ? "SIGABRT" : "signal";
}

static const char *ms_codename(int sig, int code) {
    if (code == 0) return "sent by kill()";
    if (code == -6) return "sent by raise() or abort()";
    if (sig == 11) return code == 1 ? "SEGV_MAPERR: nothing is mapped there"
                        : code == 2 ? "SEGV_ACCERR: mapped, but not for that access" : "";
    if (sig == MS_SIGBUS) return code == 1 ? "BUS_ADRALN: a misaligned address"
                               : code == 2 ? "BUS_ADRERR: no such physical address" : "";
    if (sig == 4) return "an instruction this CPU model lacks or a corrupt PC (--cpu, if the former)";
    return "";
}

static void o_where(unsigned long a, int sig, int code) {
    if (o_guarded(a, sig, code)) return;
    int i = ms_find(a);
    if (a < 4096) { o_s("a NULL pointer, plus "); o_x(a); return; }
    if (i < 0) { o_s("nothing is mapped there"); return; }
    const char *nm = ms_mt[i].name;
    if (seq(nm, "[heap]")) o_s("in the heap, offset ");
    else if (seq(nm, "[stack]")) o_s("in the stack, offset ");
    else if (!nm[0]) { o_s("in anonymous memory ("); o_s(ms_mt[i].perm); o_s(")"); return; }
    else { o_s("in "); o_loc(a); o_s(" ("); o_s(ms_mt[i].perm); o_s(")"); return; }
    o_x(a - ms_mt[i].lo); o_s(" ("); o_s(ms_mt[i].perm); o_s(")");
#ifndef RE_EMU_MALLOC_GUARD
    if (nm[1] == 'h') o_s(": which allocation, and how far past it, --malloc-guard tells");
#endif
}

static void ms_loaded_note(void);
/* NOTE: why, when re-emu itself turned the signal into this one */
static void ms_report(int sig, int code, unsigned long addr, const unsigned char *uc, const char *note) {
    unsigned long r[MS_NR];
    ms_regs(uc, r);
    unsigned long keep[3] = { r[MS_SP], r[MS_PC], addr };
    ms_regions(keep, 3);
    ms_on = 0;
    char exe[256];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof exe - 1);
    exe[n > 0 ? n : 0] = 0;
    unsigned pid = (unsigned)ms_sys(MS_GETPID, 0, 0, 0, 0, 0, 0);
    o_s("[re-emu] ---- crash report: "); o_s(exe[0] ? exe : "?"); o_s(" (pid "); o_d(pid); o_s(") ----\n");
    o_s("    signal   "); o_s(ms_signame(sig)); o_s(" ("); o_d(sig); o_c(')');
    const char *cn = note ? note : ms_codename(sig, code);
    if (*cn) { o_s(", "); o_s(cn); }
    o_c('\n');
    /* Only a fault has an address: sent by kill() or raise() (code 0 or
     * less), that field of the signal's information is the sender's pid. */
    if ((sig == 11 || sig == MS_SIGBUS) && code > 0) {
        o_s("    address  "); o_x(addr); o_s(": "); o_where(addr, sig, code); o_c('\n');
    }
    o_s("    pc       "); o_x(r[MS_PC]); o_s(": "); o_loc(r[MS_PC]);
    int pi = ms_find(r[MS_PC]);
    if (pi >= 0 && ms_mt[pi].name[0] == '/') { o_s("   ("); o_s(ms_mt[pi].name); o_c(')'); }
    o_c('\n');
    o_regs(r);
    ms_backtrace(r);
    o_history();
    write(2, ms_ob, ms_on);
    const char *dir = cfg("RE_EMU_CRASH_DIR");
    if (dir && *dir) {
        char path[256], *p = path, *end = path + sizeof path - 32;
        for (const char *s = dir; *s && p < end; ) *p++ = *s++;
        for (const char *s = "/crash-"; *s; ) *p++ = *s++;
        put_num(&p, pid); *p++ = '-'; put_num(&p, (unsigned)sig);
        for (const char *s = ".txt"; *s; ) *p++ = *s++;
        *p = 0;
        int fd = open(path, O_WRONLY | O_CREAT | MS_O_TRUNC, 0644);
        if (fd >= 0) { write(fd, ms_ob, ms_on); close(fd); }
    }
    ms_loaded_note();
}

/* -- Misaligned loads and stores (32-bit MIPS) --
 *
 * A MIPS router's kernel finishes a misaligned lh/lhu/lw/sh/sw a byte at a
 * time and the program carries on; vendor code relies on it. QEMU sends
 * SIGBUS instead. Here the SIGBUS handler does the kernel's job, in the
 * program itself, so every program re-emu's library is in gets it (the ones
 * the firmware starts too), with no debugger:
 *   - RE_EMU_FIX_UNALIGNED=1 (--fix-unaligned): every such access.
 *   - --malloc-guard alone: only accesses misaligned because of where the
 *     guard put the block (at an offset in it that is a multiple of the
 *     access size, so with malloc's usual alignment it would have been
 *     aligned). Anything else gets its SIGBUS, as without the guard.
 * In a branch delay slot QEMU reports the branch's address, as the kernel
 * does: the branch is worked out here (the registers it reads are as they
 * were before the delay slot ran), and execution goes on where it lands.
 * An access that runs past a guarded block's end (or into a freed one) is
 * reported as the overflow it is. */
#if defined(__mips__)
static int ms_fix_all;
static unsigned long ms_ov_addr;
static const char *ms_ov_note;

static unsigned long ms_greg(const unsigned char *uc, unsigned n) {
    return n ? (unsigned long)ms_u64(uc + 40 + 8 * n) : 0;
}
static void ms_put64(unsigned char *p, unsigned long v) {
    long long x = (long long)(int)v;              /* as the kernel keeps them */
    const unsigned char *b = (const unsigned char *)&x;
    for (int i = 0; i < 8; i++) p[i] = b[i];
}
static void ms_sreg(unsigned char *uc, unsigned n, unsigned long v) { if (n) ms_put64(uc + 40 + 8 * n, v); }

static int ms_is_branch(unsigned insn) {
    unsigned op = insn >> 26, rt = (insn >> 16) & 31;
    if (op == 0) return (insn & 63) == 8 || (insn & 63) == 9;              /* jr, jalr */
    if (op == 1) return rt <= 3 || (rt >= 16 && rt <= 19);                 /* bltz ... bgezall */
    return (op >= 2 && op <= 7) || (op >= 20 && op <= 23);                 /* j, jal, beq ... (+l) */
}

/* Where the branch at PC goes, and its link register set. */
static unsigned long ms_branch(unsigned char *uc, unsigned long pc, unsigned insn) {
    unsigned op = insn >> 26, rs = (insn >> 21) & 31, rt = (insn >> 16) & 31;
    long a = (long)(int)ms_greg(uc, rs), b = (long)(int)ms_greg(uc, rt);
    unsigned long yes = pc + 4 + (unsigned long)((long)(short)(insn & 0xffff) * 4), no = pc + 8, to;
    switch (op) {
    case 0:
        to = ms_greg(uc, rs);
        if ((insn & 63) == 9) ms_sreg(uc, (insn >> 11) & 31, pc + 8);     /* jalr */
        return to;
    case 1:
        to = (rt & 1) ? (a >= 0 ? yes : no) : (a < 0 ? yes : no);
        if (rt >= 16) ms_sreg(uc, 31, pc + 8);                             /* ...al */
        return to;
    case 2: case 3:
        if (op == 3) ms_sreg(uc, 31, pc + 8);
        return ((pc + 4) & 0xf0000000UL) | ((insn & 0x3ffffffUL) << 2);
    case 4: case 20: return a == b ? yes : no;
    case 5: case 21: return a != b ? yes : no;
    case 6: case 22: return a <= 0 ? yes : no;
    default:         return a > 0 ? yes : no;                             /* 7, 23 */
    }
}

/* Is [A, A+N) mapped, and writable if W? (only for --fix-unaligned outside
 * guarded blocks; the last region found is kept, as these come in runs) */
static int ms_mem_ok(unsigned long a, unsigned long n, int w) {
    static unsigned long lo, hi;
    static int wr;
    if (!(a >= lo && a + n <= hi)) {
        ms_regions(&a, 1);
        int i = ms_find(a);
        if (i < 0 || ms_mt[i].perm[0] != 'r') return 0;
        lo = ms_mt[i].lo; hi = ms_mt[i].hi; wr = ms_mt[i].perm[1] == 'w';
        if (a + n > hi) return 0;
    }
    return !w || wr;
}

/* 1: done, carry on. 0: leave the SIGBUS be. 2: it ran past a guarded
 * block or into a freed one (ms_ov_addr, ms_ov_note): an overflow. */
static int ms_fixup(unsigned char *uc, unsigned long fault) {
    unsigned long pc = (unsigned long)ms_u64(uc + 32);
    if (pc & 3) return 0;                         /* a misaligned jump, not a load */
    unsigned insn = *(const unsigned *)pc, ai = insn;
    int br = ms_is_branch(insn);
    if (br) ai = *(const unsigned *)(pc + 4);     /* the load or store in its delay slot */
    unsigned op = ai >> 26, base = (ai >> 21) & 31, rt = (ai >> 16) & 31;
    int size = op == 0x21 || op == 0x25 || op == 0x29 ? 2 : op == 0x23 || op == 0x2b ? 4 : 0;
    int store = op == 0x29 || op == 0x2b;
    if (!size) return 0;
    unsigned long a = (ms_greg(uc, base) + (unsigned long)(long)(short)(ai & 0xffff)) & 0xffffffffUL;
    if (a != fault || !(a & (unsigned long)(size - 1))) return 0;
    int g = ms_block_at(a);
#ifdef RE_EMU_MALLOC_GUARD
    if (g >= 0) {
        const struct ms_rec *r = &ms_r[g];
        if (r->state != 1) {
            ms_ov_addr = a; ms_ov_note = "a misaligned access into a freed block";
            return 2;
        }
        if (a + (unsigned long)size > r->ptr + r->size) {
            ms_ov_addr = a > r->ptr + r->size ? a : r->ptr + r->size;
            ms_ov_note = "a misaligned access re-emu finished byte by byte, which ran into the guard";
            return 2;
        }
        if (a < r->ptr && ms_mode) {
            ms_ov_addr = a;
            ms_ov_note = "a misaligned access re-emu finished byte by byte, which ran into the guard";
            return 2;
        }
        if (((a - r->ptr) & (unsigned long)(size - 1)) && !ms_fix_all) return 0;
    }
#endif
    if (g < 0 && (!ms_fix_all || !ms_mem_ok(a, (unsigned long)size, store))) return 0;
    unsigned long to = br ? ms_branch(uc, pc, insn) : pc + 4;   /* before the load changes a register */
    unsigned char *m = (unsigned char *)a;
    if (store) {
        unsigned long v = ms_greg(uc, rt);
        for (int i = 0; i < size; i++)
#if defined(__MIPSEB__)
            m[i] = (unsigned char)(v >> (8 * (size - 1 - i)));
#else
            m[i] = (unsigned char)(v >> (8 * i));
#endif
    } else {
        unsigned long v = 0;
        for (int i = 0; i < size; i++)
#if defined(__MIPSEB__)
            v = v << 8 | m[i];
#else
            v |= (unsigned long)m[i] << (8 * i);
#endif
        if (op == 0x21) v = (unsigned long)(long)(short)v;          /* lh */
        ms_sreg(uc, rt, v);
    }
    ms_put64(uc + 32, to);
    if (ms_fix_all && g < 0) {                    /* say where, for the first few places */
        static unsigned long said[5];
        static int nsaid;
        int known = 0;
        for (int i = 0; i < nsaid; i++) if (said[i] == pc) known = 1;
        if (!known && nsaid < 5) {
            said[nsaid++] = pc;
            unsigned long k[1] = { pc };
            ms_regions(k, 1);
            ms_on = 0;
            o_s("[re-emu] unaligned: finished a misaligned ");
            o_s(op == 0x21 ? "lh" : op == 0x25 ? "lhu" : op == 0x23 ? "lw" : op == 0x29 ? "sh" : "sw");
            o_s(" at "); o_loc(br ? pc + 4 : pc);
            o_s(nsaid == 5 ? " (and so on: the first 5 places are named)\n" : "\n");
            write(2, ms_ob, ms_on);
        }
    }
    return 1;
}
#endif

static int ms_report_on;

/* The signal's default action, and the signal again: the program ends as
 * it would have without this library. */
static void ms_die(int sig) {
#if defined(__mips__)
    struct { unsigned flags; void *h; unsigned mask[4]; } sa = { 0, 0, { 0, 0, 0, 0 } };
    long setsize = 16;
#else
    struct { void *h; unsigned long flags; void *restorer; unsigned mask[2]; } sa = { 0, 0, 0, { 0, 0 } };
    long setsize = 8;
#endif
    ms_sys(MS_SIGACTION, sig, (long)&sa, 0, setsize, 0, 0);
    ms_sys(MS_KILL, ms_sys(MS_GETPID, 0, 0, 0, 0, 0, 0), sig, 0, 0, 0, 0);
}

/* 1 if *P was OLD and is now NEW. */
static int ms_cas(volatile int *p, int old, int new_) {
#if defined(__arm__)
    /* the kernel's cmpxchg helper: works on every ARM, ARMv4 too */
    typedef int (*kc_t)(int, int, volatile int *);
    return ((kc_t)0xffff0fc0UL)(old, new_, p) == 0;
#else
    return __sync_bool_compare_and_swap(p, old, new_);
#endif
}

static void ms_handler(int sig, void *info, void *ucv) {
    /* The thread in here (the report and the fix-ups share buffers). Another
     * thread that faults meanwhile waits its turn: on 32-bit MIPS two threads
     * finishing misaligned accesses at once is ordinary. The same thread
     * again is a fault inside this handler. */
    static volatile int owner;
    int me = (int)ms_sys(MS_GETTID, 0, 0, 0, 0, 0, 0);
    unsigned char *uc = ucv;
    const unsigned char *in = info;
#if defined(__mips__)
    int code = *(const int *)(in + 4);
#else
    int code = *(const int *)(in + 8);
#endif
    unsigned long addr = ms_ul(in + (sizeof(long) == 8 ? 16 : 12));
    const char *note = 0;
    if (owner == me) { ms_die(sig); return; }
    while (!ms_cas(&owner, 0, me)) ms_sys(MS_YIELD, 0, 0, 0, 0, 0, 0);
#if defined(__mips__)
    if (sig == MS_SIGBUS && code == 1) {
        int r = ms_fixup(uc, addr);
        if (r == 1) { owner = 0; return; }
        if (r == 2) { sig = 11; code = 2; addr = ms_ov_addr; note = ms_ov_note; }
    }
#endif
    if (ms_report_on) ms_report(sig, code, addr, uc, note);
    ms_die(sig);
    owner = 0;
}

#if defined(__x86_64__)
/* x86-64 has no default way back from a handler: rt_sigreturn. */
__asm__(".text\n.hidden ms_restorer\nms_restorer:\n\tmov $15, %eax\n\tsyscall\n");
void ms_restorer(void);
#endif

static void ms_at_load(void) {
    static int done;
    if (done) return;
    done = 1;
    const char *t = cfg("RE_EMU_TRIAGE");
    ms_report_on = t && *t == '1';
    int fix = 0;
#if defined(__mips__)
    const char *f = cfg("RE_EMU_FIX_UNALIGNED");
    ms_fix_all = f && *f == '1';
#  ifdef RE_EMU_MALLOC_GUARD
    fix = 1;
#  else
    fix = ms_fix_all;
#  endif
#endif
    if (!ms_report_on && !fix) return;
    void *st = ms_map(65536, 3);           /* so a stack overflow is reported too */
    if (st) {
#if defined(__mips__)
        struct { void *sp; unsigned long size; int flags; } ss = { st, 65536, 0 };
#else
        struct { void *sp; int flags; unsigned long size; } ss = { st, 0, 65536 };
#endif
        ms_sys(MS_SIGALTSTACK, (long)&ss, 0, 0, 0, 0, 0);
    }
    static const int sigs[] = { MS_SIGBUS, 11, 4, 8, 6 };
    for (unsigned i = 0; i < (ms_report_on ? sizeof sigs / sizeof sigs[0] : 1); i++) {
        unsigned flags = MS_SA_SIGINFO | MS_SA_ONSTACK | MS_SA_NODEFER;
#if defined(__mips__)
        struct { unsigned flags; void (*h)(int, void *, void *); unsigned mask[4]; } sa;
        sa.flags = flags; sa.h = ms_handler;
        for (int k = 0; k < 4; k++) sa.mask[k] = 0;
        long setsize = 16;
#else
        struct { void (*h)(int, void *, void *); unsigned long flags; void *restorer; unsigned mask[2]; } sa;
        sa.h = ms_handler; sa.flags = flags; sa.restorer = 0;
        sa.mask[0] = sa.mask[1] = 0;
#  if defined(__x86_64__)
        sa.flags |= MS_SA_RESTORER; sa.restorer = (void *)ms_restorer;
#  endif
        long setsize = 8;
#endif
        ms_sys(MS_SIGACTION, sigs[i], (long)&sa, 0, setsize, 0, 0);
    }
}

/* -- exec.jsonl: each program as a JSON line (RE_EMU_EXEC_JSON) -----------
 * exec.log flattens argv into one line, which is ambiguous for an argument
 * holding a space or a ";". This has it as a vector, with the working
 * folder, uid and a monotonic time (seconds since boot, so lines from
 * different programs order correctly):
 *   {"t":12.345678,"pid":12,"ppid":1,"uid":0,"cwd":"/www","argv":[...],
 *    "inject":"command"}      ("argument", or no "inject")
 * Bytes outside printable ASCII are \u00XX, one per byte, so every byte
 * comes back exactly (as Latin-1). */
#if defined(__mips__)
#  define MS_CLOCK 4263
#  define MS_GETUID 4024
#  define MS_GETCWD 4203
#elif defined(__arm__)
#  define MS_CLOCK 263
#  define MS_GETUID 199                    /* getuid32 */
#  define MS_GETCWD 183
#elif defined(__aarch64__)
#  define MS_CLOCK 113
#  define MS_GETUID 174
#  define MS_GETCWD 17
#else
#  define MS_CLOCK 228
#  define MS_GETUID 102
#  define MS_GETCWD 79
#endif
static void o_js(const char *v) {
    o_c('"');
    for (const unsigned char *q = (const unsigned char *)v; *q; q++) {
        if (*q == '"' || *q == '\\') { o_c('\\'); o_c((char)*q); }
        else if (*q < 0x20 || *q >= 0x7f) { o_s("\\u00"); o_hex(*q, 2); }
        else o_c((char)*q);
    }
    o_c('"');
}
static void ms_exec_json(char **av, int ac, int kind) {
    const char *js = cfg("RE_EMU_EXEC_JSON");
    if (!js || !*js) return;
    struct { long s, ns; } ts = { 0, 0 };
    ms_sys(MS_CLOCK, 1 /* CLOCK_MONOTONIC */, (long)&ts, 0, 0, 0, 0);
    char cwd[512];
    long n = ms_sys(MS_GETCWD, (long)cwd, sizeof cwd, 0, 0, 0, 0);
    if (n <= 0) { cwd[0] = '?'; cwd[1] = 0; }
    ms_on = 0;
    o_s("{\"t\":"); o_d(ts.s); o_c('.');
    { long f = ts.ns / 1000; char d[6]; for (int i = 5; i >= 0; i--) { d[i] = (char)('0' + f % 10); f /= 10; } for (int i = 0; i < 6; i++) o_c(d[i]); }
    o_s(",\"pid\":"); o_d(ms_sys(MS_GETPID, 0, 0, 0, 0, 0, 0));
    o_s(",\"ppid\":"); o_d(getppid());
    o_s(",\"uid\":"); o_d(ms_sys(MS_GETUID, 0, 0, 0, 0, 0, 0));
    o_s(",\"cwd\":"); o_js(cwd);
    o_s(",\"argv\":[");
    for (int i = 0; i < ac; i++) { if (i) o_c(','); o_js(av[i]); }
    o_c(']');
    if (kind == 2) o_s(",\"inject\":\"command\"");
    else if (kind == 1) o_s(",\"inject\":\"argument\"");
    o_s("}\n");
    if (ms_on >= sizeof ms_ob - 1) return;          /* too long to be whole: left out */
    int fd = open(js, O_WRONLY | O_APPEND | O_CREAT, 0644);
    if (fd >= 0) { write(fd, ms_ob, ms_on); close(fd); }
}

/* -- --loaded: the ELF objects each program had mapped to run code -------
 * At exit (DT_FINI: -Wl,-fini=re_emu_fini), and in a crash report's
 * program as it dies, a line to RE_EMU_LOADED_LOG:
 *   {"pid":12,"exe":"/usr/bin/lua","objects":["/usr/lib/lua/luaaes.so",...]}
 * every file with an executable mapping in /proc/self/maps: the program,
 * its libraries, and modules it dlopen()ed on the way, which nothing else
 * would have pointed at. Modules are often dlclose()d before exit (Lua
 * closes its C modules), so the objects mapped just before each dlclose
 * count too. "Loaded with code mapped", not "executed": counting executed
 * addresses would need QEMU's own help. A program that ends with _exit()
 * or a signal no report covers isn't listed. */
#define LD_KEEP 64
static char ld_seen[LD_KEEP][100];
static int ld_nseen;
static void ms_loaded_keep(void) {                 /* what's mapped now, kept */
    ms_regions(0, 0);
    for (int i = 0; i < ms_nmt && ld_nseen < LD_KEEP; i++) {
        if (ms_mt[i].perm[2] != 'x' || ms_mt[i].name[0] != '/') continue;
        int dup = 0;
        for (int k = 0; k < ld_nseen && !dup; k++) if (seq(ld_seen[k], ms_mt[i].name)) dup = 1;
        if (dup) continue;
        unsigned j = 0;
        for (; ms_mt[i].name[j] && j < sizeof ld_seen[0] - 1; j++) ld_seen[ld_nseen][j] = ms_mt[i].name[j];
        ld_seen[ld_nseen++][j] = 0;
    }
}
/* The loader's own list of what's loaded (struct link_map: addr, name, ld,
 * next; uClibc's elf_resolve starts the same way, for gdb), found through
 * the program's DT_DEBUG or, on MIPS, DT_MIPS_RLD_MAP(_REL). It doesn't
 * depend on symbol order, so it sees a module that libdl loads and unloads
 * in stand-in mode too, where libdl comes before this library. Walked
 * whenever the program calls one of the functions here (open, fopen,
 * access, the time calls, select/poll): a module is noted if it's loaded
 * while the program does any of that, even if it's gone by exit. */
static int ld_on = -1;
static unsigned long *ld_rmap;
static void ld_add(const char *n) {
    if (!n || n[0] != '/' || ld_nseen >= LD_KEEP) return;
    for (int k = 0; k < ld_nseen; k++) if (seq(ld_seen[k], n)) return;
    unsigned j = 0;
    for (; n[j] && j < sizeof ld_seen[0] - 1; j++) ld_seen[ld_nseen][j] = n[j];
    ld_seen[ld_nseen++][j] = 0;
}
static void ld_find(void) {
    char exe[256];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof exe - 1);
    exe[n > 0 ? n : 0] = 0;
    ms_regions(0, 0);
    unsigned long base = 0;
    for (int i = 0; i < ms_nmt; i++)
        if (seq(ms_mt[i].name, exe) && ms_base(i) == ms_mt[i].lo) { base = ms_mt[i].lo; break; }
    unsigned long bias, dyn = base ? ms_dynamic(base, &bias) : 0;
    for (unsigned long d = dyn; d && ms_readable(d, 2 * sizeof(long)); d += 2 * sizeof(long)) {
        long tag = *(const long *)d;
        unsigned long v = *(const unsigned long *)(d + sizeof(long)), rd = 0;
        if (!tag) break;
        if (tag == 21) rd = v;                                          /* DT_DEBUG */
        else if (tag == 0x70000016L && ms_readable(v + (v < base ? bias : 0), sizeof(long)))
            rd = *(const unsigned long *)(v + (v < base ? bias : 0));   /* DT_MIPS_RLD_MAP */
        else if (tag == 0x70000035L && ms_readable(d + v, sizeof(long)))
            rd = *(const unsigned long *)(d + v);                       /* ..._REL */
        if (rd) { ld_rmap = (unsigned long *)(rd + sizeof(long)); break; }  /* r_debug.r_map */
    }
}
static void ld_tick(void) {
    if (ld_on < 0) {
        if (cfg_busy) return;               /* asked again once the settings are read */
        const char *v = cfg("RE_EMU_LOADED_LOG"); ld_on = v && *v;
    }
    if (!ld_on) return;
    static int looked;
    if (!looked) { looked = 1; ld_find(); }
    if (!ld_rmap) return;
    int n = 0;
    for (const unsigned long *m = (const unsigned long *)*ld_rmap; m && n < 256; n++,
         m = (const unsigned long *)m[3])
        ld_add((const char *)m[1]);
}
typedef int (*ld_dlclose_t)(void *);
int dlclose(void *h) {
    static ld_dlclose_t real;
    static int looked;
    const char *lg = cfg("RE_EMU_LOADED_LOG");
    if (lg && *lg) ms_loaded_keep();
    if (!looked) { looked = 1; real = (ld_dlclose_t)ms_libc_sym("dlclose"); }
    return real ? real(h) : 0;              /* none found: left loaded */
}
static void ms_loaded_note(void) {
    const char *lg = cfg("RE_EMU_LOADED_LOG");
    if (!lg || !*lg) return;
    static int done;
    if (done++) return;
    ld_tick();
    ms_loaded_keep();
    char exe[256];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof exe - 1);
    exe[n > 0 ? n : 0] = 0;
    ms_on = 0;
    o_s("{\"pid\":"); o_d(ms_sys(MS_GETPID, 0, 0, 0, 0, 0, 0));
    o_s(",\"exe\":"); o_js(exe);
    o_s(",\"objects\":[");
    for (int k = 0; k < ld_nseen; k++) { if (k) o_c(','); o_js(ld_seen[k]); }
    o_s("]}\n");
    int fd = open(lg, O_WRONLY | O_APPEND | O_CREAT, 0644);
    if (fd >= 0) { write(fd, ms_ob, ms_on); close(fd); }
}
void re_emu_fini(void) { ms_loaded_note(); }

/* -- /proc nodes the host doesn't have: --proc, --proc-overlay -------------
 *
 * The firmware's /proc is this machine's (its /proc/net is the firmware's own
 * network namespace). A vendor driver's node (/proc/<soc>/...) can't exist
 * here, and procfs can't be the lower layer of an overlay or take new
 * files. So with RE_EMU_PROC=1 an open of /proc/X goes to /.re-emu/proc/X
 * when re-emu put a file there; anything else under /proc is the real one.
 * /proc/self/net/X and /proc/PID/net/X count as /proc/net/X. open, open64,
 * openat, fopen, fopen64 and access are covered, in every program the
 * library is in; a statically linked one sees the real /proc. stat() isn't
 * covered (uClibc and glibc name it differently). Without RE_EMU_PROC these
 * are plain calls straight to the kernel. */
#if defined(__mips__)
#  define PR_OPENAT 4288
#  define PR_FACCESSAT 4300
#  define PR_LARGEFILE 0x2000
#elif defined(__arm__)
#  define PR_OPENAT 322
#  define PR_FACCESSAT 334
#  define PR_LARGEFILE 0400000
#elif defined(__aarch64__)
#  define PR_OPENAT 56
#  define PR_FACCESSAT 48
#  define PR_LARGEFILE 0
#else
#  define PR_OPENAT 257
#  define PR_FACCESSAT 269
#  define PR_LARGEFILE 0
#endif

static int pr_on = -1;

static long set_errno_ms(long r) {
    if (r < 0 && r > -4096) {
        if (__errno_location) *__errno_location() = (int)-r;
        return -1;
    }
    return r;
}
static void ms_errno_set(int e) { if (__errno_location) *__errno_location() = e; }

/* The overlay's copy of PATH into ALT (256 bytes), or 0 if it has none. */
static const char *pr_alt(const char *path, char *alt) {
    if (pr_on < 0) {
        if (cfg_busy) return 0;             /* asked again once the settings are read */
        const char *v = cfg("RE_EMU_PROC"); pr_on = v && *v == '1';
    }
    if (!pr_on || !path || !has_at(path, 0, slen(path), "/proc/", 6)) return 0;
    const char *rest = path + 6, *q = rest;
    if (has_at(q, 0, slen(q), "self/", 5)) q += 5;
    else { const char *d = q; while (*d >= '0' && *d <= '9') d++; if (d > q && *d == '/') q = d + 1; }
    if (has_at(q, 0, slen(q), "net/", 4)) rest = q;
    char *p = alt, *end = alt + 255;
    for (const char *s = "/.re-emu/proc/"; *s; ) *p++ = *s++;
    while (*rest && p < end) *p++ = *rest++;
    *p = 0;
    if (*rest) return 0;
    long fd = ms_sys(PR_FACCESSAT, -100, (long)alt, 0 /* F_OK */, 0, 0, 0);
    return fd == 0 ? alt : 0;
}

int openat(int dfd, const char *path, int flags, ...) {
    ld_tick();
    __builtin_va_list ap; __builtin_va_start(ap, flags);
    long mode = __builtin_va_arg(ap, int);
    __builtin_va_end(ap);
    char alt[256];
    const char *a = pr_alt(path, alt);
    return (int)set_errno_ms(ms_sys(PR_OPENAT, dfd, (long)(a ? a : path), flags, mode, 0, 0));
}
int open(const char *path, int flags, ...) {
    ld_tick();
    __builtin_va_list ap; __builtin_va_start(ap, flags);
    long mode = __builtin_va_arg(ap, int);
    __builtin_va_end(ap);
    char alt[256];
    const char *a = pr_alt(path, alt);
    return (int)set_errno_ms(ms_sys(PR_OPENAT, -100, (long)(a ? a : path), flags, mode, 0, 0));
}
int open64(const char *path, int flags, ...) {
    ld_tick();
    __builtin_va_list ap; __builtin_va_start(ap, flags);
    long mode = __builtin_va_arg(ap, int);
    __builtin_va_end(ap);
    char alt[256];
    const char *a = pr_alt(path, alt);
    return (int)set_errno_ms(ms_sys(PR_OPENAT, -100, (long)(a ? a : path), flags | PR_LARGEFILE, mode, 0, 0));
}
int access(const char *path, int how) {
    ld_tick();
    char alt[256];
    const char *a = pr_alt(path, alt);
    return (int)set_errno_ms(ms_sys(PR_FACCESSAT, -100, (long)(a ? a : path), how, 0, 0, 0));
}
typedef void *(*pr_fopen_t)(const char *, const char *);
static void *pr_fopen(const char *name, const char *path, const char *mode) {
    ld_tick();
    static pr_fopen_t real[2];
    int k = name[5] == '6';
    if (!real[k]) real[k] = (pr_fopen_t)ms_libc_sym(name);
    if (!real[k]) { ms_errno_set(38); return 0; }               /* ENOSYS */
    char alt[256];
    const char *a = pr_alt(path, alt);
    return real[k](a ? a : path, mode);
}
void *fopen(const char *path, const char *mode) { return pr_fopen("fopen", path, mode); }
void *fopen64(const char *path, const char *mode) { return pr_fopen("fopen64", path, mode); }
#else
static void ms_at_load(void) {}
static void ms_exec_json(char **av, int ac, int kind) { (void)av; (void)ac; (void)kind; }
void re_emu_fini(void) {}
__attribute__((unused)) static void ld_tick(void) {}
#endif

/* The same two, for loaders that run .init_array and .fini_array but not
 * DT_INIT and DT_FINI (see re_emu_loaded). */
void re_emu_fini(void);
__attribute__((constructor)) static void re_emu_ctor(void) { re_emu_loaded(); }
__attribute__((destructor)) static void re_emu_dtor(void) { re_emu_fini(); }
