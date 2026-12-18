"""re-emu on real firmware, whatever its CPU: this is where the preload
library's per-CPU parts (system calls, signal frames, the loader it has to
get past) are run and not just built.

Opt-in, since firmware can't be kept with the code:

    RE_EMU_TEST_FIRMWARE=/path/to/extracted/firmware ./run-tests

Every root filesystem under that folder (a folder with bin/busybox and lib/)
gets the same tests. Each is copied first and the copy is what runs: firmware
writes into its own root filesystem, and the originals are evidence. Only
the firmware's own busybox is relied on, so the tests fit any image; ones
that need more (an nvram tool, a telnetd) skip where it's missing.
"""
import os
import re
import shutil
import socket
import time

import pytest

from conftest import Firmware, firmware_id, firmware_roots, launcher_usable

ROOTS = firmware_roots()
pytestmark = pytest.mark.skipif(not ROOTS, reason="RE_EMU_TEST_FIRMWARE names no folder with firmware in it")


def elf_cpu(path):
    """("mips", "little") and the like, from the ELF header."""
    with open(path, "rb") as f:
        h = f.read(20)
    if h[:4] != b"\x7fELF":
        return ("?", "?")
    order = "little" if h[5] == 1 else "big"
    machine = int.from_bytes(h[18:20], order)
    return ({8: "mips", 40: "arm", 183: "aarch64", 20: "ppc", 3: "i386", 62: "x86_64"}.get(machine, str(machine)),
            order)


@pytest.fixture(scope="module", params=ROOTS, ids=[firmware_id(r) for r in ROOTS])
def fw(request, tmp_path_factory, re_env):
    why = launcher_usable()
    if why:
        pytest.skip(why)
    base = tmp_path_factory.mktemp("firmware")
    root = base / "rootfs"
    shutil.copytree(request.param, root, symlinks=True,
                    ignore=shutil.ignore_patterns(".re-emu", ".claude"), ignore_dangling_symlinks=True)
    f = Firmware(root, re_env)
    bb = os.path.realpath(os.path.join(f.root, "bin", "busybox"))
    f.cpu, f.order = elf_cpu(bb)
    qemu = {("mips", "little"): "qemu-mipsel", ("mips", "big"): "qemu-mips", ("arm", "little"): "qemu-arm",
            ("arm", "big"): "qemu-armeb", ("aarch64", "little"): "qemu-aarch64"}.get((f.cpu, f.order))
    if qemu and not shutil.which(qemu):
        pytest.skip("needs " + qemu)
    # unpacking often loses the execute bits: what --fix-perms is for
    rc, out = f.re_emu("--fix-perms", f.root)
    assert rc == 0, out
    rc, out = f.re_emu(f.root, "/bin/busybox")
    f.applets = set(re.findall(r"\b[a-z][a-z0-9_.-]+\b", out.split("unctions", 1)[-1]))
    yield f
    f.stop()


def tool(fw, name):
    for d in ("bin", "sbin", "usr/bin", "usr/sbin"):
        if os.path.lexists(os.path.join(fw.root, d, name)):
            return "/" + d + "/" + name
    return None


def test_runs_its_own_busybox(fw):
    rc, out = fw.run("/bin/busybox", "sh", "-c", "echo hello-from-$0; exit 3")
    assert rc == 3 and "hello-from-sh" in out
    assert "contained: the rootfs is its /" in out


def test_library_is_in_its_programs(fw):
    """Through LD_PRELOAD, or in front of its libc where the loader ignores
    that: either way every program is logged as it starts."""
    rc, out = fw.run("/bin/busybox", "sh", "-c", "echo x")
    assert "did not load" not in out
    log = open(fw.state("exec.log")).read()
    assert re.search(r"^\d+ \d+ /bin/busybox sh -c 'echo x'$", log, re.M), log


def test_injection_marker_is_caught(fw):
    rc, out = fw.run("/bin/busybox", "sh", "-c", "echo hi; reemuinj")
    assert "COMMAND INJECTION" in out
    rc, out = fw.run("/bin/busybox", "sh", "-c", "echo reemuinj")
    assert "COMMAND INJECTION" not in out


def test_crash_report(fw):
    """The signal frame's layout is per CPU: the registers come from it."""
    rc, out = fw.run("/bin/busybox", "sh", "-c", "kill -SEGV $$")
    assert rc == 128 + 11
    assert "crash report: /bin/busybox" in out and "sent by kill()" in out
    m = re.search(r"pc\s+0x[0-9a-f]+: (\S+)", out)
    assert m and "libc" in m.group(1).lower(), out              # in libc's kill(), by name
    assert "backtrace" in out
    assert "    address  " not in out                           # nothing faulted: it was sent
    assert "crash report saved" in out
    assert [n for n in os.listdir(fw.state("crash")) if n.endswith("-11.txt")]


def test_proc_node(fw, tmp_path):
    node = tmp_path / "node"
    node.write_text("vendor-node-content\n")
    rc, out = fw.run("--proc", "/proc/vendor/x=%s" % node, "--", "/bin/busybox", "cat", "/proc/vendor/x")
    assert rc == 0 and "vendor-node-content" in out


def test_proc_node_in_a_program_with_no_environment(fw, tmp_path):
    """As a web server starts its CGI: the settings come from /.re-emu/env."""
    if "env" not in fw.applets:
        pytest.skip("its busybox has no env")
    node = tmp_path / "node"
    node.write_text("vendor-node-content\n")
    rc, out = fw.run("--proc", "/proc/vendor/x=%s" % node, "--",
                     "/bin/busybox", "env", "-i", "/bin/busybox", "cat", "/proc/vendor/x")
    assert rc == 0 and "vendor-node-content" in out


def test_malloc_guard_runs_its_shell(fw):
    """Every allocation its shell makes goes through the guarded allocator.
    ARM's busybox keeps wider values in odd-sized blocks, which the exact
    placement misaligns (the report says so): align:8 is the answer there."""
    spec = "--malloc-guard=align:8" if fw.cpu in ("arm", "aarch64") else "--malloc-guard"
    rc, out = fw.run(spec, "--", "/bin/busybox", "sh", "-c", "echo guarded; ls / >/dev/null; echo done")
    assert rc == 0 and "guarded" in out and "\ndone\n" in out, out


def test_nvram_answers(fw, tmp_path):
    nv = tool(fw, "nvram")
    if not nv:
        pytest.skip("no nvram tool in this firmware")
    ini = tmp_path / "mine.ini"
    ini.write_text("re_emu_test_key=from-the-test\n")
    rc, out = fw.run("-n", str(ini), "--", nv, "get", "re_emu_test_key")
    if "from-the-test" not in out and "NVRAM answers" not in out:
        pytest.skip("its nvram tool doesn't go through the calls re-emu answers")
    assert "from-the-test" in out, out
    rc, out = fw.run("-n", str(ini), "--", nv, "get", "re_emu_no_such_key")
    assert "re_emu_no_such_key" in out and "asked for 1 NVRAM key" in out


def test_listening_port_is_relayed(fw):
    """bind() in its program is the library's (a system call written out per
    CPU), and the relay then offers the port on this machine."""
    if "telnetd" not in fw.applets:
        pytest.skip("its busybox has no telnetd")
    rc, out = fw.run("/bin/busybox", "telnetd", "-p", "2323", "-l", "/bin/sh")
    ports = fw.ports()
    if "2323" not in ports:
        fw.stop()
        pytest.skip("its telnetd didn't stay up here (no pty support?): " + out[-200:])
    addr, port = ports["2323"]
    assert addr == "127.0.0.1"
    end = time.time() + 10
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=3).close()
            break
        except OSError:
            if time.time() > end:
                raise
            time.sleep(0.3)
    fw.stop()


def test_probe_that_could_not_run_is_not_remembered(fw):
    """Whether its loader honours LD_PRELOAD is asked once, of its busybox,
    and remembered. A probe that itself failed (here: no such CPU model)
    used to be remembered as "it doesn't", for good."""
    cache = fw.state("loader.preload")
    fw.run("/bin/busybox", "sh", "-c", ":", check=0)
    how = open(cache).read().split("\n")[1]
    assert how in ("preload", "shadow")
    os.unlink(cache)
    rc, out = fw.run("--cpu", "no-such-cpu-model", "--", "/bin/busybox", "sh", "-c", ":")
    assert rc != 0
    assert "couldn't ask this firmware's loader" in out, out
    assert not os.path.exists(cache)
    fw.run("/bin/busybox", "sh", "-c", ":", check=0)
    assert open(cache).read().split("\n")[1] == how


def test_ps_and_stop_find_nothing_left(fw):
    fw.stop()
    rc, out = fw.re_emu("--ps", fw.root)
    assert "nothing from" in out
