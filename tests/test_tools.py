"""gdbserver-up and uart-up, as far as they go without a device: a shell on
this machine stands in for the router's, and a pseudo-terminal for the serial
port. flash-dump is only checked to parse (tests/test_lint.py): running it
would drive whatever USB programmer is plugged in.
"""
import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import threading
import time

import pytest

from conftest import BIN


def load(name):
    path = os.path.join(BIN, name)
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True   # no __pycache__ in bin/
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = keep
    return mod


# -- gdbserver-up ---------------------------------------------------------------------

@pytest.fixture(scope="module")
def gsu():
    return load("gdbserver-up")


class LocalShell:
    """A "device" whose shell is this machine's."""

    def __init__(self, prefix=""):
        self.prefix = prefix

    def run(self, cmd, check=False, **kw):
        r = subprocess.run(["sh", "-c", self.prefix + cmd], capture_output=True, text=True)
        return r.returncode, r.stdout


def test_every_toolchain_has_its_checksum(gsu):
    for cpu, (tc, _) in gsu.CPUS.items():
        assert len(gsu.BOOTLIN_SHA256.get(tc, "")) == 64, cpu
    assert len(gsu.GDB_SHA256) == 64


def test_cpu_is_read_from_the_devices_own_programs(gsu):
    assert gsu.detect_cpu(LocalShell()) == "x86_64"


def test_cpu_probe_that_reads_nothing_is_not_a_guess(gsu, capsys):
    """No dd on the device: it used to be taken for 64-bit big-endian."""
    with pytest.raises(SystemExit):
        gsu.detect_cpu(LocalShell("dd() { return 127; }; "))
    assert "couldn't read the word size and byte order" in capsys.readouterr().err


def run_gsu(*args):
    return subprocess.run([sys.executable, os.path.join(BIN, "gdbserver-up"), *args],
                          capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)


@pytest.mark.parametrize("args,says", [
    (["root@192.0.2.1", "-p", "abc", "/bin/x"], "a port number"),
    (["root@192.0.2.1", "--no-such-option", "/bin/x"], "unknown option"),
    (["root@192.0.2.1", "-p"], "needs a value"),
])
def test_bad_arguments_are_said_plainly(args, says):
    r = run_gsu(*args)
    assert r.returncode != 0 and says in r.stderr
    assert "Traceback" not in r.stderr


def test_help_and_cpu_list():
    r = run_gsu("--help")
    assert r.returncode == 0 and "gdbserver" in r.stdout
    assert "Traceback" not in r.stderr


# -- uart-up ----------------------------------------------------------------------------

@pytest.fixture
def uart(monkeypatch):
    mod = load("uart-up")
    monkeypatch.setattr(mod, "SPEEDS", [115200, 9600])      # a round of 1.2 s, not 5
    return mod


def test_textiness(uart):
    assert uart.textiness(b"U-Boot 2019.07 (Mar 02 2022)\r\nDRAM:  128 MiB\r\n") > 0.5
    assert uart.textiness(bytes([0xfe, 0x1c, 0x00, 0xf8, 0x80, 0x9e, 0xff, 0x07] * 4)) == 0
    assert uart.textiness(b"/ # ") == 0.5 and uart.textiness(b"\x00\xff#") == 0


def test_finds_a_talking_console(uart):
    master, slave = os.openpty()
    stop = threading.Event()

    def talk():
        while not stop.is_set():
            os.write(master, b"[    1.234567] Linux version 5.4.0 (gcc)\r\n")
            time.sleep(0.05)
    t = threading.Thread(target=talk, daemon=True)
    t.start()
    try:
        assert uart.detect(os.ttyname(slave), 10, True) in (115200, 9600)
    finally:
        stop.set()
        t.join(1)
        os.close(master)
        os.close(slave)


def sent_to_device(uart, listen_only, seconds):
    """Run detect() on a silent port; [(when, bytes)] it wrote to the device."""
    master, slave = os.openpty()
    os.set_blocking(master, False)
    got, t0 = [], time.time()

    def run():
        with pytest.raises(SystemExit):
            uart.detect(os.ttyname(slave), seconds, listen_only)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    while t.is_alive():
        try:
            d = os.read(master, 100)
            if d:
                got.append((time.time() - t0, d))
        except (BlockingIOError, OSError):
            pass
        time.sleep(0.02)
    os.close(master)
    os.close(slave)
    return got


def test_enter_is_sent_only_after_a_silent_round(uart):
    """Enter wakes a quiet console, and stops a boot loader's countdown: so
    not until a whole round at every speed heard nothing."""
    got = sent_to_device(uart, False, 4)
    assert got, "never pressed Enter on a silent console"
    assert all(d.strip(b"\r") == b"" for _, d in got)
    assert got[0][0] > 1.1, got                             # the first round (2 speeds x 0.6 s) only listens


def test_listen_only_sends_nothing(uart):
    assert sent_to_device(uart, True, 3) == []


def test_speeds_without_a_termios_constant(uart):
    """74880 (an ESP8266's boot ROM) goes through termios2; a standard speed
    set afterwards replaces it."""
    if not uart.CUSTOM_SPEEDS:
        pytest.skip("termios2 layout not known for this CPU")
    master, slave = os.openpty()
    try:
        def speed():
            buf = bytearray(uart._T2.size)
            uart.fcntl.ioctl(slave, uart._TCGETS2, buf)
            return uart._T2.unpack(buf)[7]
        uart.set_speed(slave, 74880)
        assert speed() == 74880
        uart.set_speed(slave, 115200)
        assert speed() == 115200
    finally:
        os.close(master)
        os.close(slave)


def test_finds_a_console_at_74880(uart, monkeypatch):
    if not uart.CUSTOM_SPEEDS:
        pytest.skip("termios2 layout not known for this CPU")
    monkeypatch.setattr(uart, "SPEEDS", [74880])
    master, slave = os.openpty()
    stop = threading.Event()

    def talk():
        while not stop.is_set():
            os.write(master, b"ets Jan  8 2013,rst cause:2, boot mode:(3,6)\r\n")
            time.sleep(0.05)
    t = threading.Thread(target=talk, daemon=True)
    t.start()
    try:
        assert uart.detect(os.ttyname(slave), 3, True) == 74880
    finally:
        stop.set()
        t.join(1)
        os.close(master)
        os.close(slave)


def test_a_close_second_speed_is_reported(uart):
    assert uart.close_second({115200: 1.0, 57600: 0.0}, 115200) is None
    assert uart.close_second({115200: 1.0, 9600: 0.5}, 115200) is None     # text beats a bare prompt
    assert uart.close_second({115200: 0.97, 230400: 0.9}, 115200) == 230400
    assert uart.close_second({115200: 1.0}, 115200) is None


@pytest.mark.parametrize("line, steps", [
    # RTS: DTR off (GPIO0 high), then RTS on 100 ms and off: esptool's reset.
    ("rts", [("off", "dtr"), ("on", "rts"), ("off", "rts")]),
    # DTR: off, on, off: a falling edge, and 100 ms low.
    ("dtr", [("off", "dtr"), ("on", "dtr"), ("off", "dtr")]),
])
def test_reset_pulses_one_line(uart, monkeypatch, line, steps):
    import struct
    names = {uart.termios.TIOCM_DTR: "dtr", uart.termios.TIOCM_RTS: "rts"}
    done = []

    def ioctl(fd, req, arg):
        done.append(("on" if req == uart.termios.TIOCMBIS else "off",
                     names[struct.unpack("i", arg)[0]]))
    monkeypatch.setattr(uart.fcntl, "ioctl", ioctl)
    monkeypatch.setattr(uart.time, "sleep", lambda s: None)
    uart.pulse_reset(99, line)
    assert done == steps


def test_reset_on_a_port_without_the_lines_is_said_plainly(uart, capsys):
    master, slave = os.openpty()                            # a pty has no DTR or RTS
    try:
        with pytest.raises(SystemExit):
            uart.pulse_reset(slave, "rts")
    finally:
        os.close(master)
        os.close(slave)
    assert "can't set RTS" in capsys.readouterr().err


def test_reset_with_a_known_speed_hands_picocom_the_open_port(uart, monkeypatch, tmp_path):
    master, slave = os.openpty()
    dev = os.ttyname(slave)
    ran, pulsed = {}, []
    monkeypatch.setattr(uart, "pulse_reset", lambda fd, line: pulsed.append((fd, line)))
    monkeypatch.setattr(uart.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(uart.os, "execvp", lambda f, argv: ran.update(argv=argv))
    monkeypatch.setattr(sys, "argv", ["uart-up", "--reset", "rts", "--log", str(tmp_path), dev, "115200"])
    try:
        uart.main()
        assert pulsed and pulsed[0][1] == "rts"
        assert os.get_inheritable(pulsed[0][0])                 # still open for picocom
        argv = ran["argv"]
        assert argv[0] == "picocom" and argv[-1] == dev
        assert "--lower-rts" in argv and "115200" in argv
    finally:
        if pulsed:
            os.close(pulsed[0][0])
        os.close(master)
        os.close(slave)


def test_not_a_serial_port_is_said_plainly(uart, tmp_path, capsys):
    f = tmp_path / "file"
    f.write_text("")
    with pytest.raises(SystemExit):
        uart.open_port(str(f))
    assert "isn't a serial port" in capsys.readouterr().err
