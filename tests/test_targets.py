"""The preload library builds for every CPU bin/re-emu can pick, warnings as
errors, and each build has the functions that CPU is meant to get. A build
check only: nothing here runs (tests/test_firmware.py does, where there is
firmware to run).
"""
import os
import re
import subprocess

import pytest

from conftest import BIN, PRELOAD_FLAGS, PRELOAD_SRC, need

# target triple, -march as bin/re-emu's ELF table gives it ("-": none)
TARGETS = [
    ("mips-linux-gnu", "mips32"), ("mipsel-linux-gnu", "mips32"),
    ("mips64-linux-gnuabi64", "mips64"), ("mips64el-linux-gnuabi64", "mips64"),
    ("mips64-linux-gnuabin32", "mips64"), ("mips64el-linux-gnuabin32", "mips64"),
    ("arm-linux-gnueabi", "armv4t"), ("armeb-linux-gnueabi", "armv4t"),
    ("arm-linux-gnueabihf", "armv6"), ("armeb-linux-gnueabihf", "armv6"),
    ("aarch64-linux-gnu", "-"), ("aarch64_be-linux-gnu", "-"),
    ("powerpc-linux-gnu", "-"), ("powerpc64-linux-gnu", "-"), ("powerpc64le-linux-gnu", "-"),
    ("i386-linux-gnu", "-"), ("x86_64-linux-gnu", "-"),
    ("riscv64-linux-gnu", "-"), ("riscv32-linux-gnu", "-"),
]
# The bind hook is a system call written out per CPU: these two have none
# (bin/re-emu says so: "the bind hook isn't built for it").
NO_BIND = {"i386-linux-gnu", "riscv32-linux-gnu"}
# Crash reports and --malloc-guard: 32-bit MIPS, ARM, AArch64, x86-64.
MEMORY = re.compile(r"^(mips(el)?-linux-gnu|arm(eb)?-linux-gnueabi(hf)?|aarch64(_be)?-linux-gnu|x86_64-linux-gnu)$")


def build(tmp_path, target, march, extra=()):
    need("clang", "ld.lld")
    flags = [] if march == "-" else ["-march=" + march]
    if target.endswith("gnueabihf"):
        flags += ["-mfpu=vfp", "-mfloat-abi=hard"]
    out = str(tmp_path / "p.so")
    r = subprocess.run(["clang", "--target=" + target, *flags, *PRELOAD_FLAGS, "-Wall", "-Wextra", "-Werror",
                        *extra, "-o", out, PRELOAD_SRC], capture_output=True, text=True)
    if r.returncode != 0 and "unknown target" in r.stderr + r.stdout:
        pytest.skip("this clang has no %s" % target)
    assert r.returncode == 0, r.stderr
    return out


def exported(so):
    need("readelf")
    out = subprocess.run(["readelf", "--dyn-syms", "-W", so], capture_output=True, text=True).stdout
    return {l.split()[-1] for l in out.splitlines() if " FUNC " in l and " UND " not in l}


@pytest.mark.parametrize("target,march", TARGETS, ids=[t for t, _ in TARGETS])
def test_builds_with_what_that_cpu_gets(tmp_path, target, march):
    syms = exported(build(tmp_path, target, march))
    assert {"re_emu_loaded", "re_emu_fini", "nvram_get", "nvram_set", "nvram_bufget"} <= syms
    assert ("bind" in syms) == (target not in NO_BIND)
    assert ({"execve", "execvp", "execl"} <= syms) == (target not in NO_BIND)
    assert ("open" in syms and "fopen" in syms) == bool(MEMORY.match(target))
    assert "malloc" not in syms                 # only with --malloc-guard


@pytest.mark.parametrize("target,march", TARGETS, ids=[t for t, _ in TARGETS])
def test_malloc_guard_builds(tmp_path, target, march):
    syms = exported(build(tmp_path, target, march, ["-DRE_EMU_MALLOC_GUARD"]))
    assert ({"malloc", "free", "calloc", "realloc"} <= syms) == bool(MEMORY.match(target))


@pytest.mark.parametrize("target,march", [TARGETS[1], TARGETS[6], TARGETS[10], TARGETS[16]],
                         ids=["mipsel", "arm", "aarch64", "x86_64"])
def test_starts_both_ways_loaders_start_a_library(tmp_path, target, march):
    """DT_INIT for old uClibc, which runs nothing else; .init_array for musl
    on ARM and AArch64, which never runs DT_INIT (there the library loaded
    and its hooks worked, but nothing it sets up at start was there: no crash
    reports, no exec log)."""
    so = build(tmp_path, target, march)
    dyn = subprocess.run(["readelf", "-d", "-W", so], capture_output=True, text=True).stdout
    for tag in ("(INIT)", "(FINI)", "(INIT_ARRAY)", "(FINI_ARRAY)"):
        assert tag in dyn, tag


def test_these_are_the_targets_the_launcher_picks():
    """Every triple in bin/re-emu's ELF table is in the list above."""
    text = open(os.path.join(BIN, "re-emu")).read()
    table = text[text.index("# -- CPU, byte order and ABI from the ELF header"):text.index("# The ELF loader it names")]
    named = set(re.findall(r'"((?:mips|arm|aarch64|powerpc|i386|x86_64|riscv)[a-z0-9_]*-linux-gnu[a-z0-9]*)"', table))
    # the ARM ones are put together from parts
    named |= {a + s for a in ("arm", "armeb") for s in ("-linux-gnueabi", "-linux-gnueabihf")}
    named |= {"aarch64-linux-gnu", "aarch64_be-linux-gnu"}
    assert named == {t for t, _ in TARGETS}
