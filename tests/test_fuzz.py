"""re-emu --fuzz: AFL++ in QEMU mode, every run inside the box. Needs AFL++
and its QEMU built (re-emu --build-afl x86_64, a long build): looked for in
$RE_EMU_TEST_AFL, else ~/.cache/re-emu-tests/afl, else ~/.re-tools/afl;
skipped without.
"""
import os
from conftest import fuzz_until_crash


def test_fuzz_without_afl_says_how_to_build_it(fw):
    if os.path.exists(os.path.join(fw.env["RE_ROOT"], "afl")):
        os.unlink(os.path.join(fw.env["RE_ROOT"], "afl"))
    seeds = os.path.join(os.path.dirname(fw.root), "seeds")
    os.makedirs(seeds, exist_ok=True)
    rc, out = fw.run("--fuzz", "-i", seeds, "-o", seeds + "-out", "--", "/bin/fuzzme")
    assert rc != 0 and "re-emu --build-afl x86_64" in out


def test_fuzz_needs_seeds_and_findings(fw):
    rc, out = fw.run("--fuzz", "--", "/bin/fuzzme")
    assert rc != 0 and "--fuzz needs -i SEEDS and -o FINDINGS" in out


def test_fuzz_finds_the_crash_one_byte_from_the_seed(fw, tmp_path):
    """AFL++ and the program share the coverage map as System V shared
    memory: with IPC of its own, as other runs have, the program couldn't
    attach it and AFL++ gave up at once ("Fork server handshake failed")."""
    found, text = fuzz_until_crash(fw, "x86_64", tmp_path, b"BUG?")
    assert found, text[-3000:]
    assert found[0][:4] == b"BUG!"
    assert "fuzzing /bin/fuzzme: each input on its stdin" in text
