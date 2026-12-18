#!/usr/bin/env python3
"""re-emu-flash.py - a flash image for firmware that reads its own flash.

  build SOURCE OUT [MODEL]
                      write OUT, the flash image re-emu serves to the firmware:
                      - SOURCE a TP-Link upgrade file (decrypted, with its
                        "fwup-ptn" table): each partition it carries goes to
                        its address in the flash layout given by the file's
                        own partition-table partition; the rest stays erased
                        (0xff), as on a router reset to factory settings.
                      - product-info, the unit's identity, isn't in upgrade
                        files: it's made up from the support list (the first
                        model, or the first matching MODEL, e.g. "AX18").
                      - otherwise SOURCE is taken as a raw chip dump (from
                        flash-dump) and copied as it is.
  show OUT            list the partitions of a TP-Link flash image.

TP-Link upgrade files: a 0x1014-byte header, then the "fwup-ptn" table
("fwup-ptn NAME base 0x... size 0x..."), with every base counted from 0x1014.
The partition-table partition is text, "partition NAME base 0x... size
0x..." per line, giving where each partition lives in flash. In flash each
partition starts with an 8-byte header (big-endian length, then 4 zero
bytes); the upgrade file has it on all but the partition table (whose content keeps
its own 4-byte prefix behind that header).
"""
import re
import struct
import sys

HDR = 0x1014
FWUP = re.compile(rb"fwup-ptn ([A-Za-z0-9_.-]+) base 0x([0-9a-fA-F]+) size 0x([0-9a-fA-F]+)")
PTN = re.compile(rb"partition ([A-Za-z0-9_.-]+) base 0x([0-9a-fA-F]+) size 0x([0-9a-fA-F]+)")


def fwup_table(data):
    out = {}
    for m in FWUP.finditer(data[:HDR + 0x1000]):
        out[m.group(1).decode()] = (int(m.group(2), 16), int(m.group(3), 16))
    return out


def flash_layout(text):
    out = {}
    for m in PTN.finditer(text):
        out[m.group(1).decode()] = (int(m.group(2), 16), int(m.group(3), 16))
    return out


SUPPORT = re.compile(r"\{product_name:([^,}]+),product_ver:([^,}]+),special_id:([0-9A-Fa-f]{8})\}")


def product_info(support, model):
    """A product-info partition for a unit the firmware supports: the first
    support-list entry, or the first whose model name contains MODEL. It is
    per-unit factory data, absent from upgrade files and erased in a fresh
    flash, but firmware checks upgrades (and more) against it."""
    entries = SUPPORT.findall(support.decode("latin-1"))
    if model:
        match = [e for e in entries if model.lower() in e[0].lower()]
        if entries and not match:
            sys.exit("--flash-model %s: not in this firmware's support list (%s)"
                     % (model, ", ".join(sorted({e[0] for e in entries}))))
        entries = match
    if not entries:
        return None, None
    name, ver, sid = entries[0]
    # The first two bytes of special_id are the country, as letters ("US",
    # "EU"); 0000 (any country) must not put NUL bytes in the text.
    try:
        country = bytes.fromhex(sid[:4]).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        country = ""
    if not (len(country) == 2 and country.isalpha()):
        country = ""
    text = ("vendor_name:TP-Link\nvendor_url:www.tp-link.com\nproduct_name:%s\n"
            "device_name:Wireless Router %s\ncountry:%s\nproduct_ver:%s\nspecial_id:%s\n"
            % (name, name, country, ver, sid)).encode()
    return struct.pack(">II", len(text), 0) + text, "%s %s %s" % (name, ver, country)


def build(src, dst, model=None):
    data = open(src, "rb").read()
    fwup = fwup_table(data)
    if not fwup:
        if b"fw-type:" in data[:0x200]:
            sys.exit("%s: a TP-Link upgrade file without a readable partition list: "
                     "it is still encrypted (decrypt it first)" % src)
        open(dst, "wb").write(data)
        print("raw flash image, %d bytes, used as it is" % len(data))
        return
    if "partition-table" not in fwup:
        sys.exit("%s: no partition-table partition in its fwup-ptn list" % src)
    base, size = fwup["partition-table"]
    layout = flash_layout(data[HDR + base:HDR + base + size])
    if not layout:
        sys.exit("%s: its partition-table partition lists no partitions" % src)
    end = max(b + s for b, s in layout.values())
    if end > 1 << 30:
        sys.exit("%s: its partition table ends at %#x, past any flash chip: corrupt?" % (src, end))
    flash_size = 1 << (end - 1).bit_length()
    flash = bytearray(b"\xff" * flash_size)
    placed, skipped = [], []
    for name, (fb, fs) in sorted(fwup.items(), key=lambda kv: kv[1][0]):
        if name not in layout:
            skipped.append(name)
            continue
        at, room = layout[name]
        chunk = data[HDR + fb:HDR + fb + fs]
        # In flash, TP-Link partitions start with an 8-byte header: the
        # length (big-endian) and 4 zero bytes. The upgrade file carries most
        # of them that way already, but not the partition table, whose own
        # 4-byte prefix (00 04 00 00) stays part of its content.
        if name == "partition-table" and not chunk.startswith(b"\0\0"):
            body = chunk.rstrip(b"\xff")              # prefix, text, NUL
            chunk = struct.pack(">II", len(body), 0) + body
        if len(chunk) > room:
            print("warning: %s is %#x bytes, its flash partition only %#x: cut short"
                  % (name, len(chunk), room), file=sys.stderr)
            chunk = chunk[:room]
        flash[at:at + len(chunk)] = chunk
        placed.append(name)
    made = ""
    if "product-info" in layout and "product-info" not in placed and "support-list" in fwup:
        sb, ss = fwup["support-list"]
        pi, who = product_info(data[HDR + sb:HDR + sb + ss], model)
        if pi:
            at, room = layout["product-info"]
            flash[at:at + min(len(pi), room)] = pi[:room]
            placed.append("product-info")
            made = "; product-info made up from its support list: %s" % who
    open(dst, "wb").write(flash)
    print("%d MiB flash image: %s from the upgrade file%s; %s erased%s" % (
        flash_size >> 20, ", ".join(placed),
        (" (not in its flash layout: %s)" % ", ".join(skipped)) if skipped else "",
        ", ".join(n for n in sorted(layout, key=lambda n: layout[n][0]) if n not in placed) or "nothing",
        made))


def show(path):
    data = open(path, "rb").read()
    # The table: the longest run of "partition ..." lines (single ones also
    # turn up as strings in the bootloader and kernel).
    best, run = [], []
    for m in PTN.finditer(data):
        if run and m.start() - run[-1].end() > 4:
            run = []
        run.append(m)
        if len(run) > len(best):
            best = list(run)
    if len(best) < 3:
        sys.exit("no TP-Link partition table found in %s" % path)
    table = flash_layout(data[best[0].start():best[-1].end()])
    for name, (b, s) in sorted(table.items(), key=lambda kv: kv[1][0]):
        used = data[b:b + s].rstrip(b"\xff")
        print("%-16s %#09x %#08x  %s" % (name, b, s, "%d bytes used" % len(used) if used else "erased"))


if __name__ == "__main__":
    if len(sys.argv) in (4, 5) and sys.argv[1] == "build":
        build(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) == 5 else None)
    elif len(sys.argv) == 3 and sys.argv[1] == "show":
        show(sys.argv[2])
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
