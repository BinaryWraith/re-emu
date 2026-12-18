#!/usr/bin/env python3
"""re-emu-nvram.py - work out a firmware's NVRAM defaults from its own files.

Used by re-emu; runnable by hand too:

  re-emu-nvram.py defaults <rootfs> [--asked FILE]   defaults as key=value, to stdout
  re-emu-nvram.py dirs <rootfs>                       /var and /tmp folders programs use
  re-emu-nvram.py mkdirs <rootfs> [--tmp D] [--var D] create them in re-emu's own /tmp, /var
                                                      (folders D under .re-emu; default tmp, var)

Sources, lowest priority first (a later source overrides an earlier one):

  1. generic   values that stop common crashes in router programs, from
               FirmAE's libnvram (github.com/pr0v3rbs/FirmAE, MIT)
  2. tables    factory-default tables compiled into the firmware's programs:
               exported ones by name (Broadcom's router_defaults, Nvrams ...)
               and, in stripped programs, unnamed ones found by their shape -
               a run of pointers to key-like and value strings
  3. files     default files at the paths vendors use (FirmAE's list), as
               key=value lines or NUL-separated key=value records
  4. found     any other file holding most of the keys the firmware has asked
               for so far (FirmAE's inferDefault idea): needs --asked

Each value is written under a comment naming where it came from.
"""
import os
import re
import stat
import struct
import sys

# --------------------------------------------------------------------------
# 1. Generic values (FirmAE sources/libnvram/config.h, NVRAM_DEFAULTS).
#    restore_defaults is 0 here: FirmAE sets 1 so the firmware's own init
#    reloads its defaults at boot; re-emu supplies them itself instead.
# --------------------------------------------------------------------------
GENERIC = [
    ("console_loglevel", "7"), ("restore_defaults", "0"), ("sku_name", ""),
    ("wla_wlanstate", ""), ("lan_if", "br0"), ("lan_ipaddr", "192.168.1.1"),
    ("lan_bipaddr", "192.168.1.255"), ("lan_netmask", "255.255.255.0"),
    ("time_zone", "PST8PDT"), ("wan_hwaddr_def", "01:23:45:67:89:ab"),
    ("wan_ifname", "eth0"), ("lan_ifnames", "eth1 eth2 eth3 eth4"),
    ("ethConver", "1"), ("lan_proto", "dhcp"), ("wan_ipaddr", "0.0.0.0"),
    ("wan_netmask", "255.255.255.0"), ("wanif", "eth0"), ("time_zone_x", "0"),
    ("rip_multicast", "0"), ("bs_trustedip_enable", "0"),
    ("et0macaddr", "01:23:45:67:89:ab"), ("filter_rule_tbl", ""),
    ("pppoe2_schedule_config", "127:0:0:23:59"), ("schedule_config", "127:0:0:23:59"),
    ("access_control_mode", "0"), ("fwpt_df_count", "0"), ("static_if_status", "1"),
    ("www_relocation", ""),
    ("http_username", "admin"), ("http_passwd", "admin"),
]
GENERIC += [(f"usb_info_dev{i}", "A200396E0402FF83@1@14.4G@U@1@USB_Storage;U:;0;0@") for i in range(0, 101)]
GENERIC += [(f"wla_ap_isolate_{i}", "") for i in range(1, 6)]
GENERIC += [(f"wlg_ap_isolate_{i}", "") for i in range(1, 6)]
GENERIC += [(f"wlg_allow_access_{i}", "") for i in range(1, 6)]
GENERIC += [(f"{i}:macaddr", "01:23:45:67:89:ab") for i in range(0, 4)]
GENERIC += [(f"lan{i}_ifnames", "") for i in range(1, 11)]

# --------------------------------------------------------------------------
# 3. Default-file paths (FirmAE's NVRAM_DEFAULTS_PATH), plus a few more.
# --------------------------------------------------------------------------
DEFAULT_FILES = [
    "/var/etc/nvram.default", "/etc/nvram.default", "/etc/nvram.conf",
    "/etc/nvram.deft", "/etc/nvram.update", "/etc/wlan/nvram_params",
    "/etc/system_nvram_defaults", "/image/mnt/nvram_ap.default",
    "/etc_ro/Wireless/RT2860AP/RT2860_default_vlan",
    "/etc_ro/Wireless/RT2860AP/RT2860_default_novlan",
    "/usr/etc/default", "/image/mnt/nvram_whp.default", "/image/mnt/nvram_rt.default",
    "/image/mnt/nvram_rpt.default", "/image/mnt/nvram.default",
    # Seen in other firmware families:
    "/etc/nvram.ini", "/etc/default/nvram", "/etc_ro/nvram_default.cfg",
    "/etc_ro/Wireless/iNIC/RT2860AP.dat", "/etc/defaults.nvram",
]
TABLE_NAMES = {"router_defaults", "Nvrams", "nvram_defaults", "default_nvram",
               "nvram_default", "defaults_nvram"}

KEY_RE = re.compile(rb"^[A-Za-z0-9_][A-Za-z0-9_.:\-\[\]/]{0,79}\Z")


def is_key(b):
    return bool(KEY_RE.match(b)) and not b.isdigit()


def txt(b):
    """Bytes as text that encodes back to the same bytes: firmware values
    aren't always UTF-8 (a GBK SSID, Latin-1 names)."""
    return b.decode("utf-8", "surrogateescape")


def is_value(b):
    # Printable text, UTF-8 allowed; some defaults (service lists) run to KBs.
    return len(b) <= 8192 and all(c >= 32 and c != 127 or c == 9 for c in b)


# --------------------------------------------------------------------------
# A small ELF reader: enough to follow pointers in data, through relocations,
# without needing section headers (often stripped in firmware).
# --------------------------------------------------------------------------
class ELF:
    def __init__(self, path):
        with open(path, "rb") as f:
            self.d = f.read()
        d = self.d
        if d[:4] != b"\x7fELF":
            raise ValueError("not ELF")
        self.bits = 64 if d[4] == 2 else 32
        self.e = "<" if d[5] == 1 else ">"
        self.ps = 8 if self.bits == 64 else 4
        self.P = self.e + ("Q" if self.bits == 64 else "I")
        self.machine = self.u16(18)
        if self.bits == 32:
            phoff, = struct.unpack(self.e + "I", d[28:32])
            phent, phnum = struct.unpack(self.e + "HH", d[42:46])
        else:
            phoff, = struct.unpack(self.e + "Q", d[32:40])
            phent, phnum = struct.unpack(self.e + "HH", d[54:58])
        self.loads, self.dyn = [], None
        for i in range(phnum):
            o = phoff + i * phent
            if self.bits == 32:
                t, off, va, _, fs, ms, fl, _ = struct.unpack(self.e + "8I", d[o:o + 32])
            else:
                t, fl = struct.unpack(self.e + "II", d[o:o + 8])
                off, va, _, fs, ms, _ = struct.unpack(self.e + "6Q", d[o + 8:o + 56])
            if t == 1:
                self.loads.append((va, off, fs, ms, fl))
            elif t == 2:
                self.dyn = (off, fs)
        self.dt = {}
        if self.dyn:
            off, size = self.dyn
            step = 2 * self.ps
            for i in range(0, size, step):
                tag, val = struct.unpack(self.e + ("qQ" if self.bits == 64 else "iI"), d[off + i:off + i + step])
                if tag == 0:
                    break
                self.dt.setdefault(tag, val)
        self._relocs = None
        self._syms = None

    def u16(self, o):
        return struct.unpack(self.e + "H", self.d[o:o + 2])[0]

    def off(self, va):
        for v, o, fs, ms, fl in self.loads:
            if v <= va < v + fs:
                return o + va - v
        return None

    def cstr(self, va, limit=8200):
        o = self.off(va)
        if o is None:
            return None
        e = self.d.find(b"\0", o, o + limit)
        return None if e < 0 else self.d[o:e]

    def word(self, va):
        o = self.off(va)
        if o is None or o + self.ps > len(self.d):
            return None
        return struct.unpack(self.P, self.d[o:o + self.ps])[0]

    # Dynamic symbols: count from DT_HASH, or walk DT_GNU_HASH.
    def symbols(self):
        if self._syms is not None:
            return self._syms
        self._syms = []
        symtab, strtab = self.dt.get(6), self.dt.get(5)
        if not symtab or not strtab:
            return self._syms
        n = 0
        if 4 in self.dt:                                   # DT_HASH
            o = self.off(self.dt[4])
            if o is not None:
                n = struct.unpack(self.e + "I", self.d[o + 4:o + 8])[0]
        elif 0x6ffffef5 in self.dt:                        # DT_GNU_HASH
            o = self.off(self.dt[0x6ffffef5])
            if o is not None:
                nb, symoff, bloom, _ = struct.unpack(self.e + "4I", self.d[o:o + 16])
                bo = o + 16 + bloom * self.ps
                buckets = struct.unpack(self.e + f"{nb}I", self.d[bo:bo + 4 * nb])
                last = max(buckets) if buckets else 0
                if last:
                    co = bo + 4 * nb + 4 * (last - symoff)
                    while co + 4 <= len(self.d):
                        h = struct.unpack(self.e + "I", self.d[co:co + 4])[0]
                        last += 1
                        co += 4
                        if h & 1:
                            break
                n = last
        so = self.off(symtab)
        if so is None:
            return self._syms
        ent = 24 if self.bits == 64 else 16
        for i in range(min(n, 200000)):
            o = so + i * ent
            if o + ent > len(self.d):
                break
            if self.bits == 32:
                name, value, size, info, _, shndx = struct.unpack(self.e + "IIIBBH", self.d[o:o + 16])
            else:
                name, info, _, shndx, value, size = struct.unpack(self.e + "IBBHQQ", self.d[o:o + 24])
            s = self.cstr(strtab + name, 200) or b""
            self._syms.append((s.decode(errors="replace"), value, size, info & 0xF, shndx))
        return self._syms

    # Relocations at data addresses: value = symbol value + addend. That one
    # rule covers RELATIVE (symbol 0) and absolute/section-relative forms
    # (e.g. MIPS REL32 against .rodata) on every architecture.
    def relocs(self):
        if self._relocs is not None:
            return self._relocs
        self._relocs = {}
        syms = None
        for tab, size, ent, rela in ((17, 18, 19, False), (7, 8, 9, True)):
            if tab not in self.dt:
                continue
            o = self.off(self.dt[tab])
            if o is None:
                continue
            esz = self.dt.get(ent, (2 if not rela else 3) * self.ps)
            for i in range(0, self.dt.get(size, 0), esz):
                rec = self.d[o + i:o + i + esz]
                if len(rec) < esz:
                    break
                if self.bits == 32:
                    r_off, info = struct.unpack(self.e + "II", rec[:8])
                    add = struct.unpack(self.e + "i", rec[8:12])[0] if rela else None
                    sym = info >> 8
                else:
                    r_off = struct.unpack(self.e + "Q", rec[:8])[0]
                    if self.machine == 8:                  # MIPS64: sym is the first word
                        sym = struct.unpack(self.e + "I", rec[8:12])[0]
                    else:
                        sym = struct.unpack(self.e + "Q", rec[8:16])[0] >> 32
                    add = struct.unpack(self.e + "q", rec[16:24])[0] if rela else None
                if add is None:
                    add = self.word(r_off)
                    if add is None:
                        continue
                sval = 0
                if sym:
                    if syms is None:
                        syms = self.symbols()
                    if sym < len(syms):
                        sval = syms[sym][1]
                self._relocs[r_off] = (sval + add) & ((1 << (8 * self.ps)) - 1)
        return self._relocs

    def ptr(self, va):
        r = self.relocs()
        return r[va] if va in r else self.word(va)

    # A table of (name, value[, flags]) pointers, read like FirmAE's
    # nvram_set_default_table: an entry is 3 words when the third is 0 or 1.
    # A table is 2 or 3 words an entry throughout, so the width is settled
    # once: a third word of 0 is as likely the end of a 2-word table as a
    # flag, and reading on from there would take whatever follows the table
    # for more of it.
    def table(self, va, limit=20000):
        out, i, width = [], 0, None
        while len(out) < limit:
            n = self.ptr(va + i * self.ps)
            if not n:
                break
            k = self.cstr(n)
            if k is None or not is_key(k):
                break
            vp = self.ptr(va + (i + 1) * self.ps)
            v = self.cstr(vp) if vp else b""
            if v is None or not is_value(v):
                break
            out.append((txt(k), txt(v)))
            if width is None:
                third = self.ptr(va + (i + 2) * self.ps)
                if third == 1:
                    width = 3
                elif third == 0:
                    nxt = self.ptr(va + (i + 3) * self.ps)
                    nk = self.cstr(nxt) if nxt else None
                    if nk is None or not is_key(nk):
                        break                      # the table ends here, either way
                    width = 3
                else:
                    width = 2
            i += width
        self.table_width = width or 2            # words per entry, for _find_tables
        return out

    def data_segments(self):
        for v, o, fs, ms, fl in self.loads:
            if fl & 2:                                     # writable: .data
                yield v, fs

    def uses_nvram(self):
        return any("nvram" in n.lower() for n, *_ in self.symbols())

    # Unnamed tables: runs of at least `need` entries, in programs that use
    # NVRAM at all, with enough non-empty values to be settings rather than
    # (say) a table of names and function pointers.
    def find_tables(self, need=20):
        if not self.uses_nvram():
            return []
        # ... and with names that are (nearly) all different: a list of
        # command lines ("killall", "-9", "pppd", ...) reads as pairs too.
        return [(va, t) for va, t in self._find_tables(need)
                if sum(1 for _, v in t if v) >= len(t) // 5
                and len({k for k, _ in t}) * 5 >= len(t) * 4]

    def _find_tables(self, need):
        found, seen_end = [], -1
        for v, fs in self.data_segments():
            step = self.ps
            va = v
            while va < v + fs:
                if va < seen_end:
                    va += step
                    continue
                t = self.table(va, limit=50000)
                if len(t) >= need:
                    found.append((va, t))
                    # skip past all of it: 2 or 3 words an entry (a 3-word
                    # table skipped as 2-word would be found again from
                    # two thirds in, as a table of its own)
                    seen_end = va + len(t) * self.table_width * step
                    va = seen_end
                else:
                    va += step
        return found


def walk(root, skip_dirs=(".re-emu", "proc", "sys", "dev")):
    for d, dirs, files in os.walk(root):
        if d == root:
            dirs[:] = [x for x in dirs if x not in skip_dirs]
        for f in files:
            p = os.path.join(d, f)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                yield p, st.st_size


def parse_text(data):
    """key=value lines, or NUL-separated key=value records (both kinds can
    appear in one blob). Lines without a key-like name are skipped."""
    out = []
    for rec in re.split(rb"[\r\n\0]+", data):
        if b"=" not in rec or rec.startswith((b"#", b";")):
            continue
        k, v = rec.split(b"=", 1)
        if k[-1:] in (b" ", b"\t"):                # "key = value": the spaces aren't the value's
            v = v.lstrip(b" \t")
        k = k.strip()
        if is_key(k) and is_value(v):
            out.append((txt(k), txt(v)))
    return out


def resolve(root, guest):
    """A guest path inside the rootfs, following links inside it."""
    cur = []                           # components below root; ".." never leaves it
    parts = [x for x in guest.split("/") if x]
    hops = 0
    while parts:
        c = parts.pop(0)
        if c == ".":
            continue
        if c == "..":
            if cur:
                cur.pop()
            continue
        nxt = os.path.join(root, *cur, c)
        if os.path.islink(nxt):
            hops += 1
            if hops > 40:
                return None
            t = os.readlink(nxt)
            parts = [x for x in t.split("/") if x] + parts
            if t.startswith("/"):
                cur = []
        else:
            cur.append(c)
    return os.path.join(root, *cur)


def defaults(root, asked_file=None):
    sections = []                      # (heading, [(k, v)]), lowest priority first
    sections.append(("generic values that stop common crashes (from FirmAE)", GENERIC))
    named_sections, unnamed_sections = [], []
    report = []

    # 2. tables
    elfs = []
    for p, size in walk(root):
        if size < 64 or size > 16 << 20:
            continue
        try:
            with open(p, "rb") as f:
                if f.read(4) != b"\x7fELF":
                    continue
        except OSError:
            continue
        elfs.append(p)
    tables_seen = set()
    for p in elfs:
        try:
            elf = ELF(p)
        except Exception:
            continue
        rel = "/" + os.path.relpath(p, root)
        named = []
        try:                                # a truncated or corrupt ELF: skip it, not the rootfs
            syms = elf.symbols()
        except Exception:
            continue
        for name, value, size, typ, shndx in syms:
            if name in TABLE_NAMES and typ == 1 and shndx != 0 and value:
                try:
                    t = elf.table(value)
                except Exception:
                    continue
                if t:
                    named.append((value, t))
                    named_sections.append((f"table {name} in {rel} ({len(t)} entries)", t))
                    report.append(f"{rel}: {name}, {len(t)} entries")
        named_at = {v for v, _ in named}
        try:
            unnamed = elf.find_tables()
        except Exception:
            unnamed = []
        for va, t in unnamed:
            if va in named_at or any(abs(va - v) < 64 for v in named_at):
                continue
            sig = tuple(t[:5])
            if sig in tables_seen:
                continue
            tables_seen.add(sig)
            unnamed_sections.append((f"unnamed table at 0x{va:x} in {rel} ({len(t)} entries)", t))
            report.append(f"{rel}: unnamed table at 0x{va:x}, {len(t)} entries")

    sections += unnamed_sections + named_sections     # named tables outrank guessed ones

    # 3. known default files
    used = set()
    for g in DEFAULT_FILES:
        p = resolve(root, g)
        if p and os.path.isfile(p):
            try:
                kv = parse_text(open(p, "rb").read())
            except OSError:
                continue
            if kv:
                used.add(os.path.realpath(p))
                sections.append((f"default file {g} ({len(kv)} entries)", kv))
                report.append(f"{g}: {len(kv)} entries")

    # 4. files holding most of the keys asked for so far (FirmAE inferDefault)
    asked = []
    if asked_file and os.path.exists(asked_file):
        asked = sorted({l.strip() for l in open(asked_file, errors="replace") if l.strip()})
    if len(asked) >= 5:
        # A key at the start of a record, as a settings file has it: "ssid="
        # is also in "wl0_ssid=", and that would count a key the file lacks.
        # Records end with a newline or a NUL, as parse_text takes them.
        needles = [b"\n" + k.encode() + b"=" for k in asked]
        need = max(3, len(needles) // 2 + 1)
        for p, size in walk(root):
            if size > 4 << 20 or os.path.realpath(p) in used:
                continue
            try:
                data = open(p, "rb").read()
            except OSError:
                continue
            # Not programs, and not scripts: "lan_ipaddr=$(nvram get lan_ipaddr)"
            # is a script's variable, and its text is no default value.
            if data[:4] == b"\x7fELF" or data[:2] == b"#!":
                continue
            seen = b"\n" + data.replace(b"\r\n", b"\n").replace(b"\0", b"\n")
            hits = sum(1 for n in needles if n in seen)
            if hits >= need:
                kv = parse_text(data)
                if kv:
                    rel = "/" + os.path.relpath(p, root)
                    sections.append((f"found: {rel} holds {hits} of the {len(asked)} keys asked for ({len(kv)} entries)", kv))
                    report.append(f"{rel}: holds {hits}/{len(asked)} asked keys, {len(kv)} entries")

    total = {}
    out = ["# NVRAM defaults worked out from the firmware by re-emu-nvram.py.",
           "# Generated: edit <rootfs>.nvram.ini instead, which overrides these.", ""]
    for head, kv in sections:
        out.append(f"# --- {head}")
        for k, v in kv:
            out.append(f"{k}={v}")
            total[k] = v
        out.append("")
    sys.stdout.flush()
    sys.stdout.buffer.write("\n".join(out).encode("utf-8", "surrogateescape"))
    firm = len({k for h, kv in sections[1:] for k, _ in kv})
    print(f"{firm} keys from the firmware" + (": " + "; ".join(report) if report else " (none found)"),
          file=sys.stderr)


def dirs(root):
    """Folders under /var and /tmp that programs name in their strings
    (FirmAE fixImage.sh), for re-emu to create in its own /var and /tmp."""
    pat = re.compile(rb"(/(?:var|tmp)/[A-Za-z0-9_.\-/]+)/[A-Za-z0-9_.\-]+")
    out = set()
    for sub in ("bin", "sbin", "usr/bin", "usr/sbin", "usr/lib", "lib"):
        # Links followed inside the rootfs only: an image's "lib -> /usr/lib"
        # is its own /usr/lib, not this machine's.
        base = resolve(root, sub)
        if not base or not os.path.isdir(base):
            continue
        for p, size in walk(base, skip_dirs=()):
            if size > 8 << 20:
                continue
            try:
                data = open(p, "rb").read()
            except OSError:
                continue
            for m in pat.finditer(data):
                dpath = m.group(1).decode(errors="replace")
                if not re.search(r"%|/\.\.|//", dpath) and len(dpath) < 120:
                    out.add(dpath)
    print("\n".join(sorted(out)))


def boot_mount_dir(p, most=16, biggest=65536):
    """Is <rootfs>/tmp or /var a folder the device mounts over at boot? Empty
    in the image, or holding only a few small placeholder files (TP-Link
    ships /tmp/is_online): no folders and no links. re-emu mounts its own
    over it, seeded with those files. Keep in step with the same test in
    re-emu itself."""
    if not os.path.isdir(p) or os.path.islink(p):
        return False
    try:
        names = os.listdir(p)
    except OSError:
        return False
    if len(names) > most:
        return False
    for n in names:
        st = os.lstat(os.path.join(p, n))
        if not stat.S_ISREG(st.st_mode) or st.st_size > biggest:
            return False
    return True


def seed_placeholders(rootfd, dstfd, top):
    """Copy the image's placeholder files from <rootfs>/<top> into re-emu's
    own folder (open as dstfd) the first time, so the firmware still finds
    them. Links are never followed on either side, and nothing already there
    is replaced."""
    try:
        src = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=rootfd)
    except OSError:
        return
    dst = os.dup(dstfd)
    try:
        for n in os.listdir(src):
            try:
                i = os.open(n, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=src)
            except OSError:
                continue
            try:
                st = os.fstat(i)
                if not stat.S_ISREG(st.st_mode):
                    continue
                o = os.open(n, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            stat.S_IMODE(st.st_mode) & 0o777, dir_fd=dst)
                with os.fdopen(o, "wb") as f:
                    f.write(os.read(i, 65536))
            except OSError:
                pass                          # already there, or in the way
            finally:
                os.close(i)
    finally:
        os.close(src)
        os.close(dst)


def mkdirs(root, where=None):
    """Create /var/run, /var/log ... and the /var and /tmp folders programs
    name (dirs()), inside re-emu's own /tmp and /var (<rootfs>/.re-emu/tmp,
    .re-emu/var), for whichever of those re-emu mounts (an empty /tmp or
    /var in the image). The firmware can write in those folders, so every
    step is opened without following symlinks: nothing it plants there can
    turn this into a write somewhere else on the host."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def opendir(parent_fd, name, create):
        if create:
            try:
                os.mkdir(name, 0o755, dir_fd=parent_fd)
            except FileExistsError:
                pass
        return os.open(name, flags, dir_fd=parent_fd)

    ours = {t for t in ("tmp", "var") if boot_mount_dir(os.path.join(root, t))}
    # Where /var's contents land: its own folder, or (via a link like
    # /var -> /tmp/var) inside re-emu's /tmp.
    var_base = None
    vp = os.path.join(root, "var")
    if "var" in ours:
        var_base = ("var", [])
    elif os.path.islink(vp):
        parts = [x for x in os.readlink(vp).split("/") if x and x != "."]
        if parts and parts[0] == "tmp" and "tmp" in ours and ".." not in parts:
            var_base = ("tmp", parts[1:])

    wanted = ["/var/run", "/var/log", "/var/lock", "/var/tmp"]
    cache = os.path.join(root, ".re-emu", "dirs.list")
    try:
        listed = open(cache).read().split()
    except OSError:
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dirs(root)
        listed = buf.getvalue().split()
        try:
            fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(listed) + "\n")
        except OSError:
            pass
    wanted += listed

    # Where each one is kept, under .re-emu: tmp and var, or (--fresh-tmp)
    # a folder of the run's own, like fresh/1234/tmp.
    where = dict({"tmp": "tmp", "var": "var"}, **(where or {}))

    def descend(fd, comps):
        """FD's folder comps[0]/comps[1]/..., made as needed. FD is closed
        either way: on the way down, or when a step fails."""
        try:
            for comp in comps:
                if comp in (".", ".."):
                    raise OSError("bad folder name")
                nfd = opendir(fd, comp, True)
                os.close(fd)
                fd = nfd
        except OSError:
            os.close(fd)
            raise
        return fd

    def topdir(statefd, top):
        return descend(os.dup(statefd), [c for c in where[top].split("/") if c])

    rootfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    made = 0
    try:
        statefd = opendir(rootfd, ".re-emu", True)
        for top in sorted(ours):
            try:
                fd = topdir(statefd, top)
                seed_placeholders(rootfd, fd, top)
                os.close(fd)
            except OSError:
                pass
        for g in wanted:
            parts = [x for x in g.split("/") if x]
            if not parts or ".." in parts or "." in parts:
                continue
            if parts[0] == "tmp" and "tmp" in ours:
                top, rest = "tmp", parts[1:]
            elif parts[0] == "var" and var_base:
                top, rest = var_base[0], var_base[1] + parts[1:]
            else:
                continue
            try:
                os.close(descend(topdir(statefd, top), rest))
                made += 1
            except OSError:
                continue                 # a symlink or a file in the way: skip
        os.close(statefd)
    finally:
        os.close(rootfd)
    print(f"{made} folder(s) ready in /tmp and /var", file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("defaults", "dirs", "mkdirs"):
        print(__doc__)
        sys.exit(2)
    root = os.path.realpath(sys.argv[2])
    if sys.argv[1] == "dirs":
        dirs(root)
    elif sys.argv[1] == "mkdirs":
        where = {}
        for opt, top in (("--tmp", "tmp"), ("--var", "var")):
            if opt in sys.argv:
                where[top] = sys.argv[sys.argv.index(opt) + 1]
        mkdirs(root, where)
    else:
        asked = None
        if "--asked" in sys.argv:
            asked = sys.argv[sys.argv.index("--asked") + 1]
        defaults(root, asked)
