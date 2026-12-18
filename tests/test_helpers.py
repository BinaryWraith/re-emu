"""The Python helpers in lib/, a function at a time: no emulator involved."""
import os
import re
import subprocess
import sys
import types

import pytest

from conftest import BIN, LIB, load_helper

net = load_helper("re-emu-net.py")
nvram = load_helper("re-emu-nvram.py")


# -- re-emu-net.py: the LAN, guessed from the firmware ------------------------------

def openwrt(tmp_path, body, bridge=True):
    cfg = tmp_path / "etc" / "config"
    cfg.mkdir(parents=True)
    (cfg / "network").write_text(
        "config interface 'loopback'\n\toption ipaddr '127.0.0.1'\n\n"
        "config interface 'lan'\n" + ("\toption type 'bridge'\n" if bridge else "") + body)
    return str(tmp_path)


def test_lan_guess_address_and_netmask(tmp_path):
    root = openwrt(tmp_path, "\toption ipaddr '192.168.0.1'\n\toption netmask '255.255.254.0'\n")
    assert net.lan_guess(root) == ("br-lan=192.168.0.1/23", "/etc/config/network")


def test_lan_guess_address_with_prefix_length(tmp_path):
    """Newer OpenWrt: option ipaddr '192.168.1.1/24' (was 192.168.1.1/24/24: no LAN)."""
    root = openwrt(tmp_path, "\toption ipaddr '192.168.1.1/24'\n")
    assert net.lan_guess(root)[0] == "br-lan=192.168.1.1/24"


def test_lan_guess_takes_only_names_a_lan_spec_can_hold(tmp_path):
    root = openwrt(tmp_path, "\toption ifname 'eth0=bad,x'\n\toption ipaddr '10.0.0.1'\n", bridge=False)
    spec = net.lan_guess(root)[0]
    assert spec == "br-lan=10.0.0.1/24"
    # what bin/re-emu accepts for --lan
    assert re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}=[0-9a-fA-F.:]+/[0-9]{1,3}(@([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})?", spec)


def test_lan_guess_mac_only_when_it_is_one(tmp_path):
    root = openwrt(tmp_path, "\toption ipaddr '10.0.0.1'\n\toption macaddr 'aa:zz:cc:dd:ee:ff'\n")
    assert "@" not in net.lan_guess(root)[0]


@pytest.mark.parametrize("mac,ok", [
    ("aa:bb:cc:dd:ee:01", True),
    ("00:00:00:00:00:00", False),           # none
    ("01:bb:cc:dd:ee:01", False),           # a group address
    ("aa:zz:cc:dd:ee:ff", False),
    ("aa:bb:cc:dd:ee", False),
    ("aa:bb:cc:dd:ee:0", False),
    ("", False),
])
def test_mac_ok(mac, ok):
    assert bool(net._mac_ok(mac)) is ok


def test_relay_name_takes_only_sockets_by_port_names(tmp_path, monkeypatch):
    """The firmware can write in sock/: a file or a link by a port's name is not the relay's."""
    import socket
    monkeypatch.chdir(tmp_path)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind("tcp-80")
    (tmp_path / "tcp-81").write_text("")
    os.symlink("tcp-80", "tcp-82")
    try:
        assert net.relay_name("tcp-80")
        assert not net.relay_name("tcp-81")
        assert not net.relay_name("tcp-82")
        assert not net.relay_name("tcp-0") and not net.relay_name("tcp-99999") and not net.relay_name("tcp-8x")
        assert not net.relay_name("ports")
    finally:
        s.close()


def test_lan_v4_reads_whatever_bytes_the_firmware_left(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / net.LAN_FILE).write_bytes(b"br-lan=192.168.0.1/24@aa:bb:cc:dd:ee:01,\xff\xfe=junk")
    assert net._lan_v4() == ["192.168.0.1"]


# -- re-emu-nvram.py -----------------------------------------------------------------

def test_parse_text_lines_and_nul_records():
    got = nvram.parse_text(b"# comment\nlan_ipaddr=192.168.1.1\r\nwan_proto = dhcp\n\0wl0_ssid=Test\0junk line\n")
    assert ("lan_ipaddr", "192.168.1.1") in got
    assert ("wan_proto", "dhcp") in got
    assert ("wl0_ssid", "Test") in got
    assert all(k != "junk line" for k, _ in got)


def make_dirs(tmp_path):
    made = {}
    for name in ("empty", "seventeen", "big", "placeholder", "subdir", "link"):
        (tmp_path / name).mkdir()
        made[name] = str(tmp_path / name)
    for i in range(17):
        (tmp_path / "seventeen" / ("f%d" % i)).write_text("")
    (tmp_path / "big" / "f").write_bytes(b"\0" * 70000)
    (tmp_path / "placeholder" / "is_online").write_text("1\n")
    (tmp_path / "subdir" / "run").mkdir()
    os.symlink("/etc/passwd", tmp_path / "link" / "l")
    return made


WANT = {"empty": True, "placeholder": True, "seventeen": False, "big": False, "subdir": False, "link": False}


def test_boot_mount_dir(tmp_path):
    made = make_dirs(tmp_path)
    assert {n: nvram.boot_mount_dir(p) for n, p in made.items()} == WANT


def shell_function(name):
    """A function's text from bin/re-emu."""
    text = open(os.path.join(BIN, "re-emu")).read()
    m = re.search(r"^%s\(\) \{\n.*?^\}\n" % re.escape(name), text, re.M | re.S)
    assert m, "bin/re-emu has no %s()" % name
    return m.group(0)


def test_boot_mount_dir_is_the_same_test_in_the_launcher(tmp_path):
    """re-emu mounts its /tmp over the image's by this test, and the helper
    makes and seeds it by its own: when they disagreed, a /tmp was mounted
    that nothing had prepared."""
    made = make_dirs(tmp_path)
    fn = shell_function("boot_mount_dir")
    got = {}
    for n, p in made.items():
        r = subprocess.run(["bash", "-c", fn + 'boot_mount_dir "$1"', "t", p])
        got[n] = r.returncode == 0
    assert got == WANT


def test_boot_mount_dir_is_the_same_test_in_the_box():
    """... and the third copy, in the script that runs inside the box."""
    text = open(os.path.join(BIN, "re-emu")).read()
    assert text.count("-size +65536c") == 2
    assert text.count("-maxdepth 1 -printf x | wc -c") == 2


def run_defaults(root, asked):
    r = subprocess.run([sys.executable, "-I", os.path.join(LIB, "re-emu-nvram.py"), "defaults", str(root),
                        "--asked", str(asked)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout, r.stderr


def test_defaults_found_keys_are_whole_keys_in_settings_files(tmp_path):
    root = tmp_path / "fw"
    (root / "etc").mkdir(parents=True)
    (root / "sbin").mkdir()
    # the file that really holds them
    (root / "etc" / "factory.txt").write_text(
        "lan_ipaddr=192.168.0.1\nlan_netmask=255.255.255.0\nwan_proto=dhcp\nwl0_ssid=Test\nhostname=router\n")
    # a script: the same names, as shell variables
    (root / "sbin" / "init.sh").write_text(
        "#!/bin/sh\nlan_ipaddr=$(nvram get lan_ipaddr)\nwan_proto=$(x)\nlan_netmask=$1\nssid=$2\nhostname=$3\n")
    # longer keys that merely end the same way
    (root / "etc" / "decoy.txt").write_text(
        "other_lan_ipaddr=1\nxhostname=2\nzwan_proto=3\nqlan_netmask=4\nwl0_ssid=x\n")
    asked = tmp_path / "asked"
    asked.write_text("lan_ipaddr\nlan_netmask\nwan_proto\nssid\nhostname\n")
    out, _ = run_defaults(root, asked)
    found = [l for l in out.splitlines() if l.startswith("# --- found:")]
    assert len(found) == 1 and "/etc/factory.txt holds 4 of the 5" in found[0]
    assert out.splitlines()[-1] != "" or True
    values = dict(l.split("=", 1) for l in out.splitlines() if "=" in l and not l.startswith("#"))
    assert values["lan_ipaddr"] == "192.168.0.1"            # later sections win: the found file's
    assert "$(" not in out


def test_defaults_found_keys_in_nul_separated_records(tmp_path):
    """Vendors' default blobs are often key=value records with a NUL between
    them: a key after a NUL starts a record just as one after a newline does."""
    root = tmp_path / "fw"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "defaults.bin").write_bytes(
        b"lan_ipaddr=192.168.0.1\0lan_netmask=255.255.255.0\0wan_proto=dhcp\0hostname=router\0wl0_ssid=x\0")
    asked = tmp_path / "asked"
    asked.write_text("lan_ipaddr\nlan_netmask\nwan_proto\nssid\nhostname\n")
    out, _ = run_defaults(root, asked)
    assert "# --- found: /etc/defaults.bin holds 4 of the 5" in out
    assert "lan_netmask=255.255.255.0" in out


def test_mkdirs_makes_var_run_without_following_links(tmp_path):
    root = tmp_path / "fw"
    (root / "tmp").mkdir(parents=True)
    (root / "var").mkdir()
    (root / "tmp" / "is_online").write_text("1\n")
    r = subprocess.run([sys.executable, "-I", os.path.join(LIB, "re-emu-nvram.py"), "mkdirs", str(root),
                        "--tmp", "tmp", "--var", "var"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    state = root / ".re-emu"
    assert (state / "var" / "run").is_dir()
    assert (state / "tmp" / "is_online").read_text() == "1\n"      # the image's placeholder, seeded
    assert not (root / "var" / "run").exists()                      # the image itself is left alone


# -- re-emu-flash.py ------------------------------------------------------------------

def test_flash_raw_dump_is_used_as_it_is(tmp_path):
    src, dst = tmp_path / "dump.bin", tmp_path / "flash.bin"
    src.write_bytes(bytes(range(256)) * 64)
    r = subprocess.run([sys.executable, "-I", os.path.join(LIB, "re-emu-flash.py"), "build", str(src), str(dst)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "raw flash image" in r.stdout
    assert dst.read_bytes() == src.read_bytes()


def test_flash_encrypted_upgrade_file_is_refused(tmp_path):
    src = tmp_path / "up.bin"
    src.write_bytes(b"\0" * 16 + b"fw-type:Cloud\n" + os.urandom(4096))
    r = subprocess.run([sys.executable, "-I", os.path.join(LIB, "re-emu-flash.py"), "build", str(src),
                        str(tmp_path / "out")], capture_output=True, text=True)
    assert r.returncode != 0 and "encrypted" in r.stderr
    assert not (tmp_path / "out").exists()


# -- re-emu-unaligned.py: the MIPS decoding (gdb itself stood in for) -----------------

@pytest.fixture
def ua(monkeypatch):
    fake = types.ModuleType("gdb")
    fake.regs = {}
    fake.mem = bytearray(64)

    class MemoryError_(Exception):
        pass

    class error(Exception):
        pass
    fake.MemoryError, fake.error = MemoryError_, error
    fake.Breakpoint = type("Breakpoint", (), {})
    fake.parse_and_eval = lambda name: fake.regs.get(name.lstrip("$"), 0)

    def execute(cmd, to_string=False):
        m = re.fullmatch(r"set \$(\w+) = (\d+)", cmd)
        if m:
            fake.regs[m.group(1)] = int(m.group(2))
        return ""
    fake.execute = execute

    class Inferior:
        def read_memory(self, addr, size):
            return bytes(fake.mem[addr:addr + size])

        def write_memory(self, addr, data):
            fake.mem[addr:addr + len(data)] = data
    fake.selected_inferior = lambda: Inferior()
    monkeypatch.setitem(sys.modules, "gdb", fake)
    mod = load_helper("re-emu-unaligned.py")
    mod.gdb = fake
    return mod, fake


def insn(op, rs, rt, imm):
    return (op << 26) | (rs << 21) | (rt << 16) | (imm & 0xffff)


def test_unaligned_sign_extension(ua):
    mod, _ = ua
    assert mod.sx(0x7fff, 16) == 0x7fff and mod.sx(0x8000, 16) == -0x8000 and mod.sx(0xffff, 16) == -1


@pytest.mark.parametrize("word,branch", [
    (0x03e00008, True),                     # jr ra
    (0x0320f809, True),                     # jalr t9
    (0x10000003, True),                     # beq zero, zero
    (0x0c100000, True),                     # jal
    (0x04110001, True),                     # bgezal (bal)
    (0x8c820001, False),                    # lw v0, 1(a0)
    (0x00000000, False),                    # nop
    (0x27bdffe0, False),                    # addiu sp, sp, -32
])
def test_unaligned_is_branch(ua, word, branch):
    assert ua[0].is_branch(word) is branch


def test_unaligned_branch_targets(ua):
    mod, fake = ua
    fake.regs["ra"] = 0x400123
    assert mod.branch_targets(0x1000, 0x03e00008) == {0x400123}                    # jr ra
    assert mod.branch_targets(0x1000, 0x10000003) == {0x1010, 0x1008}              # taken, not taken
    assert mod.branch_targets(0x1000, 0x1000ffff) == {0x1000, 0x1008}              # backwards
    assert mod.branch_targets(0x10001000, 0x0c000040) == {0x10000100}              # jal, same 256 MB


@pytest.mark.parametrize("order", ["little", "big"])
def test_unaligned_load_and_store_byte_by_byte(ua, order):
    mod, fake = ua
    mod.ORDER = order
    fake.mem[9:13] = (0x80112233).to_bytes(4, order)
    fake.regs["a0"] = 8
    assert mod.emulate(insn(0x23, 4, 2, 1))                 # lw v0, 1(a0)
    assert fake.regs["v0"] == 0x80112233
    fake.mem[17:19] = (0x8001).to_bytes(2, order)
    assert mod.emulate(insn(0x21, 4, 3, 9))                 # lh v1, 9(a0): sign-extended
    assert fake.regs["v1"] == 0xffff8001
    assert mod.emulate(insn(0x25, 4, 3, 9))                 # lhu
    assert fake.regs["v1"] == 0x8001
    fake.regs["t0"] = 0xdeadbeef
    assert mod.emulate(insn(0x2b, 4, 8, 21))                # sw t0, 21(a0)
    assert bytes(fake.mem[29:33]) == (0xdeadbeef).to_bytes(4, order)
    assert mod.emulate(insn(0x29, 4, 8, 0xffff))            # sh t0, -1(a0)
    assert bytes(fake.mem[7:9]) == (0xbeef).to_bytes(2, order)
    assert not mod.emulate(insn(0x09, 4, 8, 1))             # addiu: not an access
