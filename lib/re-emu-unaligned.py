# re-emu-unaligned.py - fix up unaligned memory accesses for MIPS firmware
# under qemu-user, the way a router's own kernel does.
#
# On a real MIPS router, a 2- or 4-byte load or store from an address that
# isn't a multiple of its size traps into the kernel, which quietly does the
# access a byte at a time and carries on. Vendor code leans on that (TP-Link's
# nvrammanager reads firmware headers at odd offsets). qemu-user doesn't do
# it: the program gets SIGBUS and dies.
#
# re-emu --fix-unaligned starts QEMU with its debugger stub on a Unix socket
# and runs this inside gdb-multiarch, attached to it. Every SIGBUS stops in
# gdb; this script decodes the instruction, does the access with byte reads
# and writes, and moves on, so the program never sees the signal.
#
#   - lh, lhu, lw, sh, sw (MIPS32, either byte order): the ones compilers emit.
#   - In a branch delay slot QEMU keeps the pending branch in its own state,
#     so the program counter can't simply be moved on: the access is done,
#     the instruction is replaced with a nop for one pass, QEMU finishes the
#     branch, and the instruction is put back where execution lands.
#   - Anything else (an unknown instruction, a bad address) gets its SIGBUS
#     delivered after all, as it would without this.
#
# Lines starting "[unaligned]" are what re-emu shows; the rest is gdb's.
import sys

if __name__ == "__main__" and sys.argv[1:2] == ["--pipe"]:
    # gdb's "target remote | CMD" end: carry stdin/stdout to QEMU's Unix
    # socket (by relative path: socket paths are limited to 108 bytes).
    import os, select, socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(sys.argv[2])
    i, o = sys.stdin.fileno(), sys.stdout.fileno()
    while True:
        r, _, _ = select.select([i, s], [], [])
        if i in r:
            d = os.read(i, 65536)
            if not d:
                break
            s.sendall(d)
        if s in r:
            d = s.recv(65536)
            if not d:
                break
            os.write(o, d)
    sys.exit(0)

import gdb

NAMES = ["zero", "at", "v0", "v1", "a0", "a1", "a2", "a3",
         "t0", "t1", "t2", "t3", "t4", "t5", "t6", "t7",
         "s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7",
         "t8", "t9", "k0", "k1", "gp", "sp", "s8", "ra"]
LOADS = {0x21: (2, True), 0x25: (2, False), 0x23: (4, False)}   # lh, lhu, lw
STORES = {0x29: 2, 0x2b: 4}                                       # sh, sw

ORDER = "big"
fixed = 0
places = {}
last_stop = [None]
exited = [False]


def say(msg):
    print("[unaligned] " + msg, flush=True)


def reg(n):
    return int(gdb.parse_and_eval("$" + NAMES[n])) & 0xffffffff


def setreg(n, v):
    if n:
        gdb.execute("set $%s = %d" % (NAMES[n], v & 0xffffffff), to_string=True)


def pc():
    return int(gdb.parse_and_eval("$pc")) & 0xffffffff


def read(addr, size):
    return int.from_bytes(bytes(gdb.selected_inferior().read_memory(addr, size)), ORDER)


def write(addr, value, size):
    gdb.selected_inferior().write_memory(addr, (value & ((1 << (8 * size)) - 1)).to_bytes(size, ORDER))


def sx(v, bits):
    return v - (1 << bits) if v & (1 << (bits - 1)) else v


def is_branch(insn):
    op, rt = insn >> 26, (insn >> 16) & 31
    if op == 0:
        return (insn & 63) in (8, 9)                          # jr, jalr
    if op == 1:
        return rt in (0, 1, 2, 3, 16, 17, 18, 19)            # bltz/bgez(+l, +al)
    if op == 0x11:
        return (insn >> 21) & 31 == 8                         # bc1f, bc1t (+l)
    return op in (2, 3, 4, 5, 6, 7, 20, 21, 22, 23)          # j, jal, beq... (+l)


def branch_targets(bpc, binsn):
    """Every place execution can go after the branch at bpc."""
    op = binsn >> 26
    if op == 0:
        return {reg((binsn >> 21) & 31)}
    if op in (2, 3):
        return {((bpc + 4) & 0xf0000000) | ((binsn & 0x3ffffff) << 2)}
    return {(bpc + 4 + (sx(binsn & 0xffff, 16) << 2)) & 0xffffffff, bpc + 8}


def before_of(here):
    """The instruction before HERE (is HERE in its delay slot?), or 0 where
    there is none to read: the first instruction of a mapping."""
    try:
        return read(here - 4, 4)
    except gdb.MemoryError:
        return 0


def emulate(insn):
    """Do the access insn makes, byte by byte. False if it isn't one we know."""
    op, base, rt = insn >> 26, (insn >> 21) & 31, (insn >> 16) & 31
    addr = (reg(base) + sx(insn & 0xffff, 16)) & 0xffffffff
    if op in LOADS:
        size, signed = LOADS[op]
        v = read(addr, size)
        setreg(rt, sx(v, 16) if signed else v)
    elif op in STORES:
        write(addr, reg(rt), STORES[op])
    else:
        return False
    return True


def on_stop(event):
    last_stop[0] = event


def on_exit(event):
    exited[0] = True


def cont():
    last_stop[0] = None
    gdb.execute("continue", to_string=True)
    return last_stop[0]


def is_sigbus(event):
    return isinstance(event, gdb.SignalEvent) and event.stop_signal == "SIGBUS"


def fix(depth=0):
    """Handle the SIGBUS the program is stopped on. False: deliver it."""
    global fixed
    here = pc()
    try:
        insn = read(here, 4)
        before = before_of(here)
        # A delay-slot load can overwrite the register holding the jump target.
        where = branch_targets(here - 4, before) if is_branch(before) else None
        if not emulate(insn):
            say("can't fix the instruction at %#x (%08x): delivering SIGBUS" % (here, insn))
            return False
    except gdb.MemoryError as e:
        say("bad address at %#x (%s): delivering SIGBUS" % (here, e))
        return False
    fixed += 1
    places[here] = places.get(here, 0) + 1
    if where is None:
        gdb.execute("set $pc = %d" % (here + 4), to_string=True)
        return True
    # In a delay slot: nop it out for one pass and let QEMU finish the branch.
    # Only this thread runs meanwhile, where the target can do that: another
    # one passing the same instruction would find the nop and skip its access.
    # Whatever fails on the way (a breakpoint at an unmapped branch target,
    # the write itself), the instruction, the breakpoints and the scheduler
    # are put back before the error goes on to the caller.
    bps, locked, nopped = [], False, False
    try:
        for t in where:
            bps.append(gdb.Breakpoint("*%d" % t, internal=True))
        try:
            gdb.execute("set scheduler-locking on", to_string=True)
            locked = True
        except gdb.error:
            pass
        write(here, 0, 4)
        nopped = True
        event = cont()
    finally:
        if nopped and not exited[0]:
            try:
                write(here, insn, 4)
            except gdb.error:
                pass
        for b in bps:
            try:
                b.delete()
            except (gdb.error, RuntimeError):
                pass
        if locked:
            try:
                gdb.execute("set scheduler-locking off", to_string=True)
            except gdb.error:
                pass
    if exited[0] or event is None or (not is_sigbus(event) and pc() in where):
        return True
    if is_sigbus(event) and depth < 8:
        return fix(depth + 1)
    return True


def run():
    global ORDER
    for c in ("set pagination off", "set confirm off", "set print inferior-events off",
              "set auto-solib-add off", "set height 0"):
        gdb.execute(c, to_string=True)
    ORDER = "little" if "little" in gdb.execute("show endian", to_string=True) else "big"
    gdb.events.stop.connect(on_stop)
    gdb.events.exited.connect(on_exit)
    # Every other signal goes straight to the program as usual.
    gdb.execute("handle all nostop noprint pass", to_string=True)
    gdb.execute("handle SIGBUS stop print nopass", to_string=True)
    say("attached: fixing up unaligned accesses")
    while not exited[0]:
        try:
            event = cont()
        except gdb.error as e:
            if not exited[0]:
                say("gdb: %s" % e)
            break
        if exited[0] or event is None:
            break
        if is_sigbus(event):
            try:
                ok = fix()
            except gdb.error as e:          # not a reason to end without detaching
                if exited[0]:
                    break
                say("gdb: %s: delivering SIGBUS" % e)
                ok = False
            if not ok:
                try:
                    gdb.execute("signal SIGBUS", to_string=True)
                except gdb.error:
                    pass
                break
    if not exited[0]:
        try:
            gdb.execute("detach", to_string=True)    # never kill it on the way out
        except gdb.error:
            pass
    top = sorted(places.items(), key=lambda kv: -kv[1])[:5]
    say("fixed %d unaligned access(es)%s" % (
        fixed, (" at " + ", ".join("%#x x%d" % kv for kv in top)) if top else ""))


# -- In your own gdb session: re-emu -g PORT --fix-unaligned ------------------
#
# QEMU's debugger stub takes one connection, so with -g there's no room for
# a second gdb doing the fix-ups: your session does them. "python arm()"
# turns every SIGBUS into a catchpoint whose (silent) commands do the access
# and continue, so you only stop where you asked to. A fix in a delay slot
# puts the instruction back from a breakpoint that never stops you. One that
# can't be fixed leaves you stopped at the fault, with the reason; "signal
# SIGBUS" then lets the program have it.

restore_bps = []


class Restore(gdb.Breakpoint):
    """Where a branch lands after a delay-slot fix-up: put the instruction
    back (once, for the whole group) and carry on without stopping."""

    def __init__(self, addr, group):
        super().__init__("*%d" % addr, internal=True)
        self.group = group

    def stop(self):
        g = self.group
        if not g["done"]:
            write(g["slot"], g["insn"], 4)
            g["done"] = True
        return False


def armed_fix():
    """The SIGBUS catchpoint's commands call this; then they continue."""
    global fixed
    for b in [b for b in restore_bps if b.group["done"]]:   # tidy finished ones
        restore_bps.remove(b)
        try:
            b.delete()
        except RuntimeError:
            pass
    here = pc()
    try:
        insn = read(here, 4)
        before = before_of(here)
        # A delay-slot load can overwrite the register holding the jump target.
        where = branch_targets(here - 4, before) if is_branch(before) else None
        ok = emulate(insn)
    except gdb.MemoryError as e:
        raise gdb.GdbError("[unaligned] bad address at %#x (%s): stopped here; "
                           "'signal SIGBUS' gives the program its signal" % (here, e))
    if not ok:
        raise gdb.GdbError("[unaligned] can't fix the instruction at %#x (%08x): stopped here; "
                           "'signal SIGBUS' gives the program its signal" % (here, insn))
    fixed += 1
    places[here] = places.get(here, 0) + 1
    if fixed <= 10 or fixed % 100 == 0:
        say("fixed %s at %#x (%d so far)" % (
            {0x21: "lh", 0x25: "lhu", 0x23: "lw", 0x29: "sh", 0x2b: "sw"}[insn >> 26], here, fixed))
    if where is None:
        gdb.execute("set $pc = %d" % (here + 4), to_string=True)
        return
    group = {"slot": here, "insn": insn, "done": False}
    for t in where:
        restore_bps.append(Restore(t, group))
    write(here, 0, 4)                       # a nop for this one pass


def arm():
    global ORDER
    ORDER = "little" if "little" in gdb.execute("show endian", to_string=True) else "big"
    gdb.execute("handle SIGBUS nostop noprint nopass", to_string=True)
    gdb.execute("catch signal SIGBUS", to_string=True)
    gdb.execute("commands $bpnum\nsilent\npython armed_fix()\ncontinue\nend", to_string=True)
    num = int(gdb.parse_and_eval("$bpnum"))
    say("armed: misaligned loads and stores are finished as a router's kernel would "
        "(catchpoint %d; 'delete %d' to stop)" % (num, num))
