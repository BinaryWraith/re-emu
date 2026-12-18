"""The preload library where it is hardest to get right: on other CPUs, on
faults that really happen. tests/progs built for MIPS (both byte orders), ARM
and AArch64 with Bootlin's musl toolchains, and run by bin/re-emu from a root
filesystem made of the toolchain's own C library and those programs.

Needs the toolchains (tests/get-toolchains fetches them, about 100 MB each);
without them, or without that CPU's QEMU, these are skipped. musl is also a
third C library for the library to live with, after uClibc (the firmware
tests) and glibc (the tests on this machine).
"""
import glob
import os
import re
import shutil
import subprocess

import pytest

from conftest import PROGS, Firmware, fuzz_until_crash, launcher_usable

CPUS = {            # name: (QEMU, byte order)
    "mipsel": ("qemu-mipsel", "little"),
    "mips": ("qemu-mips", "big"),
    "arm": ("qemu-arm", "little"),
    "aarch64": ("qemu-aarch64", "little"),
}
SIGBUS = 7          # as QEMU dies of it on this machine (the program's own number for it differs on MIPS)
SOURCES = ("heap", "crash", "nvram", "bindprobe", "procread", "unaligned", "execenv", "fuzzme")


def toolchains():
    return os.environ.get("RE_EMU_TEST_TOOLCHAINS") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "re-emu-tests", "toolchains")


def compiler(cpu):
    found = sorted(g for g in glob.glob(os.path.join(toolchains(), cpu, "bin", "*-linux-*-gcc"))
                   if os.access(g, os.X_OK))
    return found[0] if found else None


@pytest.fixture(scope="module", params=list(CPUS))
def cx(request, tmp_path_factory, re_env):
    cpu = request.param
    qemu, order = CPUS[cpu]
    why = launcher_usable()
    if why:
        pytest.skip(why)
    gcc = compiler(cpu)
    if not gcc:
        pytest.skip("no %s toolchain in %s (tests/get-toolchains %s)" % (cpu, toolchains(), cpu))
    if not shutil.which(qemu):
        pytest.skip("needs " + qemu)
    root = tmp_path_factory.mktemp("cross-" + cpu) / "rootfs"
    for d in ("bin", "lib", "tmp", "var", "proc", "sys", "dev", "etc"):
        (root / d).mkdir(parents=True)
    sysroot = subprocess.run([gcc, "-print-sysroot"], capture_output=True, text=True, check=True).stdout.strip()
    # the C library and its loader, as the programs will ask for them
    for lib in glob.glob(os.path.join(sysroot, "lib", "*.so*")) + glob.glob(os.path.join(sysroot, "usr", "lib", "libgcc_s.so*")):
        dst = root / "lib" / os.path.basename(lib)
        if os.path.islink(lib):
            os.symlink(os.path.basename(os.readlink(lib)), dst)
        elif not dst.exists():
            shutil.copy(lib, dst)
    for name in SOURCES:
        r = subprocess.run([gcc, "-O0", "-fno-builtin", "-o", str(root / "bin" / name),
                            os.path.join(PROGS, name + ".c")], capture_output=True, text=True)
        assert r.returncode == 0, "%s: %s" % (name, r.stderr)
    f = Firmware(root, re_env)
    f.cpu, f.order = cpu, order
    yield f
    f.stop()


def body(out):
    """What the program itself printed, and the report: re-emu's own lines about the set-up left out."""
    return "\n".join(l for l in out.splitlines()
                     if not re.match(r"\[re-emu\] (network:|contained:|injection check|built the|files:|/bin/\S+: \w+, )", l))


def test_library_loads(cx):
    rc, out = cx.run("/bin/heap", "ok")
    assert rc == 0 and "survived" in out and "did not load" not in out
    assert re.search(r"^\d+ \d+ /bin/heap ok$", open(cx.state("exec.log")).read(), re.M)


# -- faults that really happen: the signal frame, per CPU ---------------------------

def test_null_pointer_report(cx):
    rc, out = cx.run("/bin/crash", "null")
    assert rc == 128 + 11, body(out)
    assert "crash report: /bin/crash" in out and "SIGSEGV" in out
    assert re.search(r"address\s+0x0: a NULL pointer", out), body(out)
    assert re.search(r"pc\s+0x[0-9a-f]+: crash[ +]0x", out), body(out)      # in the program, not somewhere else
    assert re.search(r"#0\s+0x[0-9a-f]+\s+crash[ +]0x", out), body(out)


def test_null_pointer_plus_offset(cx):
    rc, out = cx.run("/bin/crash", "null", "offset")
    assert re.search(r"address\s+0x10: a NULL pointer, plus 0x10", out), body(out)


def test_abort_report(cx):
    rc, out = cx.run("/bin/crash", "abort")
    assert rc == 128 + 6, body(out)
    assert "SIGABRT" in out and "crash report" in out


# -- --malloc-guard: the page protections, and the fault's address, per CPU ----------

def test_guard_leaves_a_correct_program_alone(cx):
    rc, out = cx.run("--malloc-guard", "--", "/bin/heap", "ok")
    assert rc == 0 and "survived" in out, body(out)


def test_guard_overflow(cx):
    rc, out = cx.run("--malloc-guard", "--", "/bin/heap", "overflow")
    assert rc == 128 + 11, body(out)
    assert "1 byte past the end (offset +13) of a 13-byte allocation" in out, body(out)
    assert re.search(r"made at heap[ +]0x", out), body(out)                 # the call site, by module


def test_overflow_goes_unnoticed_without_the_guard(cx):
    rc, out = cx.run("/bin/heap", "overflow")
    assert rc == 0 and "survived" in out


def test_guard_underflow(cx):
    rc, out = cx.run("--malloc-guard=underflow", "--", "/bin/heap", "underflow")
    assert rc == 128 + 11, body(out)
    assert "1 byte before the start (offset -1) of a 13-byte allocation" in out, body(out)


def test_guard_use_after_free(cx):
    rc, out = cx.run("--malloc-guard", "--", "/bin/heap", "uaf")
    assert rc == 128 + 11, body(out)
    assert "USE AFTER FREE" in out and "freed at heap" in out, body(out)


def test_guard_double_free(cx):
    rc, out = cx.run("--malloc-guard", "--", "/bin/heap", "double")
    assert rc == 128 + 6, body(out)
    assert "malloc-guard: double free" in out, body(out)


# -- the hooks that are system calls written out per CPU ------------------------------

def test_nvram(cx, tmp_path):
    ini = tmp_path / "mine.ini"
    ini.write_text("lan_ipaddr=10.9.8.7\n")
    rc, out = cx.run("-n", str(ini), "--", "/bin/nvram", "get", "lan_ipaddr", "no_such_key")
    assert "lan_ipaddr=[10.9.8.7]" in out and "no_such_key=[]" in out, body(out)
    assert "asked for 1 NVRAM key" in out and "no_such_key" in out


def test_nvram_set(cx, tmp_path):
    ini = tmp_path / "mine.ini"
    ini.write_text("wan_proto=dhcp\n")
    rc, out = cx.run("-n", str(ini), "--", "/bin/nvram", "setget", "wan_proto", "pppoe")
    assert "wan_proto=[pppoe]" in out, body(out)


def test_bind_in_its_own_network(cx):
    rc, out = cx.run("/bin/bindprobe", "0.0.0.0", "8080")
    assert "bound 0.0.0.0:8080" in out, body(out)
    rc, out = cx.run("/bin/bindprobe", "0.0.0.0", "80")                    # root there: low ports too
    assert "bound 0.0.0.0:80" in out, body(out)


def test_bind_address_it_does_not_have(cx):
    """The router's LAN address when it isn't the one re-emu gave it: loopback."""
    rc, out = cx.run("/bin/bindprobe", "192.0.2.77", "8080")
    assert "bound 127.0.0.1:8080" in out, body(out)
    assert "[re-emu] bind 192.0.2.77:8080 -> 127.0.0.1:8080" in out


@pytest.mark.parametrize("how", ["open", "fopen", "access"])
def test_proc_node(cx, tmp_path, how):
    node = tmp_path / "node"
    node.write_text("vendor-node\n")
    rc, out = cx.run("--proc", "/proc/vendor/x=%s" % node, "--", "/bin/procread", how, "/proc/vendor/x")
    assert ("read: vendor-node" in out) or ("\nthere\n" in out), body(out)


def test_files_still_open_without_proc(cx):
    """open and fopen are the library's own on these CPUs, --proc or not."""
    rc, out = cx.run("/bin/procread", "fopen", "/proc/self/cmdline")
    assert "read: /bin/procread" in out, body(out)
    rc, out = cx.run("/bin/procread", "open", "/no/such/file")
    assert "\nmissing\n" in out


@pytest.mark.parametrize("how", ["execve", "execle", "execvp", "execlp"])
def test_library_stays_in_a_program_started_with_no_environment(cx, tmp_path, how):
    ini = tmp_path / "mine.ini"
    ini.write_text("k=still-here\n")
    target = "/bin/nvram" if how in ("execve", "execle") else "nvram"
    rc, out = cx.run("-n", str(ini), "-E", "PATH=/bin", "--", "/bin/execenv", how, target, "get", "k")
    assert "k=[still-here]" in out, body(out)
    log = open(cx.state("exec.log")).read()
    assert re.search(r"^\d+ \d+ \S*nvram get k$", log, re.M), log          # and it is logged


# -- misaligned loads and stores (32-bit MIPS) -----------------------------------------

def want_unaligned(order):
    if order == "little":
        return "lw=05040302 lhu=0706 lh=-257", "sw=efbeadde sh=feca next=08"
    return "lw=02030405 lhu=0607 lh=-2", "sw=deadbeef sh=cafe next=08"


def test_unaligned_is_a_sigbus_under_qemu(cx):
    if not cx.cpu.startswith("mips"):
        pytest.skip("32-bit MIPS only: elsewhere the CPU does misaligned accesses itself")
    rc, out = cx.run("/bin/unaligned")
    assert rc == 128 + SIGBUS, body(out)
    assert "SIGBUS" in out and "BUS_ADRALN" in out and "try --fix-unaligned" in out, body(out)


def test_fix_unaligned_finishes_them(cx):
    if not cx.cpu.startswith("mips"):
        pytest.skip("32-bit MIPS only")
    rc, out = cx.run("--fix-unaligned", "--", "/bin/unaligned")
    loads, stores = want_unaligned(cx.order)
    assert rc == 0, body(out)
    assert loads in out and stores in out, body(out)
    assert "unaligned: finished a misaligned" in out


def test_elsewhere_misaligned_accesses_just_work(cx):
    if cx.cpu.startswith("mips"):
        pytest.skip("not on MIPS")
    rc, out = cx.run("/bin/unaligned")
    loads, stores = want_unaligned(cx.order)
    assert rc == 0 and loads in out and stores in out, body(out)


def test_fix_unaligned_is_refused_elsewhere(cx):
    if cx.cpu.startswith("mips"):
        pytest.skip("not on MIPS")
    rc, out = cx.run("--fix-unaligned", "--", "/bin/unaligned")
    assert rc != 0 and "is for 32-bit MIPS" in out


# -- --fuzz, with the library in the program ----------------------------------------------

def test_fuzz_finds_the_crash(cx, tmp_path):
    """Skipped for CPUs AFL++'s QEMU isn't built for (re-emu --build-afl CPU)."""
    found, text = fuzz_until_crash(cx, cx.cpu, tmp_path, b"BUG?")
    assert found, text[-3000:]
    assert found[0][:4] == b"BUG!"
