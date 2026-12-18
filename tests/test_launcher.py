"""bin/re-emu from end to end, on a scratch root filesystem: this machine's
static busybox and tests/progs, so no firmware and no cross-CPU QEMU. The
programs are statically linked, so the preload library isn't in them: these
tests are about the launcher (the box, the network relays, the state it
keeps), and tests/test_preload.py is about the library.
"""
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.request

import pytest

from conftest import BIN


def http_get(port, path="/index.html", wait=15):
    end = time.time() + wait
    while True:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path), timeout=5) as r:
                return r.read().decode()
        except OSError:
            if time.time() > end:
                raise
            time.sleep(0.3)


def listening_on(port):
    """The local addresses with a TCP listener on PORT, from ss."""
    out = subprocess.run(["ss", "-ltnH"], capture_output=True, text=True).stdout
    found = set()
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 4 and f[3].rsplit(":", 1)[-1] == str(port):
            found.add(f[3].rsplit(":", 1)[0])
    return found


# -- one program -------------------------------------------------------------------

def test_runs_a_program_and_passes_its_exit_status(fw):
    rc, out = fw.run("/bin/busybox", "sh", "-c", "echo out-of-the-box; exit 7")
    assert rc == 7
    assert "out-of-the-box" in out
    assert "contained: the rootfs is its /" in out


def test_program_sees_the_firmware_as_its_root(fw):
    rc, out = fw.run("/bin/busybox", "sh", "-c", "ls /; cat /www/index.html; id -u")
    assert rc == 0
    assert "hello from the firmware" in out
    assert "\n0\n" in out                                       # root, in its own namespace
    assert "home" not in out.split("contained", 1)[1].split()   # not this machine's /


def test_program_by_its_path_on_disk(fw):
    rc, out = fw.re_emu(fw.root, os.path.join(fw.root, "bin", "busybox"), "echo", "by-host-path")
    assert rc == 0 and "by-host-path" in out


def test_script_runs_with_the_firmwares_interpreter(fw):
    script = os.path.join(fw.root, "bin", "hello.sh")
    with open(script, "w") as f:
        f.write("#!/bin/sh\necho script-says-$1\n")
    os.chmod(script, 0o755)
    rc, out = fw.run("/bin/hello.sh", "hi")
    assert rc == 0 and "script-says-hi" in out


def test_working_directory(fw):
    rc, out = fw.run("-C", "/www", "--", "/bin/busybox", "pwd")
    assert rc == 0 and "\n/www\n" in out


def test_environment_from_e_and_env_file(fw, tmp_path):
    envf = tmp_path / "cgi.env"
    envf.write_text("# a request\nREQUEST_METHOD=GET\nQUERY_STRING=a=1&b=two words\nFROM=file\n")
    rc, out = fw.run("--env-file", str(envf), "-E", "FROM=option", "--",
                     "/bin/busybox", "sh", "-c", 'echo "$REQUEST_METHOD|$QUERY_STRING|$FROM"')
    assert rc == 0 and "GET|a=1&b=two words|option" in out


def test_signal_death_is_reported(fw):
    rc, out = fw.run("/bin/busybox", "sh", "-c", "kill -SEGV $$")
    assert rc == 128 + 11
    assert "crashed (SIGSEGV" in out


# -- what it refuses ---------------------------------------------------------------

@pytest.mark.parametrize("args,says", [
    (["--no-such-option"], "unknown option"),
    (["-g", "notaport"], "a port number"),
    (["--port-shift", "x"], "--port-shift"),
    (["--malloc-guard=bogus"], "--malloc-guard"),
    (["--client", "not-an-ip"], "--client"),
    (["--lan", "nonsense"], "--lan"),
    (["--snapshot", "../escape"], "snapshot name"),
    (["--follow-fork"], "needs -g"),
])
def test_bad_options_are_refused_before_anything_runs(fw, args, says):
    rc, out = fw.run(*args, "--", "/bin/busybox", "echo", "ran-anyway")
    assert rc != 0
    assert says in out and "ran-anyway" not in out


def test_slash_is_never_a_rootfs(fw):
    for args in (["/", "/bin/true"], ["--stop", "/"], ["--ps", "/"]):
        rc, out = fw.re_emu(*args)
        assert rc != 0 and "is this machine" in out


def test_missing_program_and_missing_rootfs(fw):
    rc, out = fw.run("/bin/nothing-here")
    assert rc != 0 and "can't find" in out
    rc, out = fw.re_emu(fw.root + "-nope", "/bin/busybox")
    assert rc != 0 and "no such rootfs" in out


def test_state_folder_that_is_a_link_is_refused(fw, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, fw.state())
    rc, out = fw.run("/bin/busybox", "true")
    assert rc != 0 and "symbolic link" in out
    assert not os.listdir(elsewhere)


def test_program_that_lost_its_execute_bit(fw):
    os.chmod(os.path.join(fw.root, "bin", "busybox"), 0o644)
    rc, out = fw.run("/bin/busybox", "true")
    assert rc != 0 and "--fix-perms" in out
    rc, out = fw.re_emu("--fix-perms", fw.root)
    assert rc == 0
    rc, out = fw.run("/bin/busybox", "echo", "back")
    assert rc == 0 and "back" in out


# -- saved settings ----------------------------------------------------------------

def test_conf_file_next_to_the_rootfs(fw):
    with open(fw.root + ".re-emu.conf", "w") as f:
        f.write("# for every run\n-C /www\n-E FROM=conf\n")
    rc, out = fw.run("/bin/busybox", "sh", "-c", 'echo "$(pwd)|$FROM"')
    assert rc == 0 and "/www|conf" in out and "settings from" in out
    rc, out = fw.run("-E", "FROM=line", "--", "/bin/busybox", "sh", "-c", 'echo "$(pwd)|$FROM"')
    assert "/www|line" in out                                   # the command line wins
    rc, out = fw.run("--no-conf", "--", "/bin/busybox", "sh", "-c", 'echo "$(pwd)|$FROM"')
    assert "/|\n" in out


def test_conf_file_with_something_that_is_not_an_option(fw):
    with open(fw.root + ".re-emu.conf", "w") as f:
        f.write("/bin/busybox\n")
    rc, out = fw.run("/bin/busybox", "echo", "ran-anyway")
    assert rc != 0 and "ran-anyway" not in out
    assert "each line is an option" in out and "can't use" in out


# -- /tmp and /var -----------------------------------------------------------------

def test_tmp_lasts_between_runs_and_is_not_the_images(fw):
    fw.run("/bin/busybox", "sh", "-c", "echo kept > /tmp/note", check=0)
    rc, out = fw.run("/bin/busybox", "cat", "/tmp/note")
    assert rc == 0 and "kept" in out
    assert os.listdir(os.path.join(fw.root, "tmp")) == []       # the image's own is untouched
    assert open(fw.state("tmp", "note")).read() == "kept\n"


def test_fresh_tmp_starts_empty(fw):
    fw.run("/bin/busybox", "sh", "-c", "echo kept > /tmp/note", check=0)
    rc, out = fw.run("--fresh-tmp", "--", "/bin/busybox", "sh", "-c", "ls /tmp/note 2>&1; echo status-$?")
    assert "status-0" not in out
    rc, out = fw.run("/bin/busybox", "cat", "/tmp/note")        # the kept one is still there
    assert "kept" in out


def test_var_run_is_made(fw):
    rc, out = fw.run("/bin/busybox", "sh", "-c", "test -d /var/run && echo has-var-run")
    assert "has-var-run" in out


def test_image_tmp_with_real_content_is_left_as_it_is(fw):
    """More than a few placeholder files: the firmware's own folder, not a
    mount point. (The launcher used to mount over it anyway, unprepared.)"""
    for i in range(20):
        open(os.path.join(fw.root, "tmp", "shipped-%d" % i), "w").close()
    rc, out = fw.run("/bin/busybox", "sh", "-c", "ls /tmp | wc -l")
    assert rc == 0 and "\n20\n" in out


def test_changed_files_are_listed(fw):
    rc, out = fw.run("/bin/busybox", "sh", "-c", "echo x > /tmp/made-by-the-run")
    assert "created" in out and "/tmp/made-by-the-run" in out
    rc, out = fw.run("--no-diff", "--", "/bin/busybox", "sh", "-c", "echo x > /tmp/another")
    assert "/tmp/another" not in out


def test_snapshot_and_from_snapshot(fw):
    fw.run("--snapshot", "base", "--", "/bin/busybox", "sh", "-c", "echo booted > /tmp/state", check=0)
    rc, out = fw.re_emu("--snapshots", fw.root)
    assert "base" in out
    # a run from the snapshot changes its own copy, not the snapshot
    fw.run("--from-snapshot", "base", "--", "/bin/busybox", "sh", "-c", "echo changed > /tmp/state", check=0)
    rc, out = fw.run("--from-snapshot", "base", "--", "/bin/busybox", "cat", "/tmp/state")
    assert rc == 0 and "\nbooted\n" in out and "\nchanged\n" not in out
    rc, out = fw.re_emu("--drop-snapshot", "base", fw.root)
    assert rc == 0
    rc, out = fw.run("--from-snapshot", "base", "--", "/bin/busybox", "true")
    assert rc != 0 and "no snapshot called base" in out


# -- daemons, and the network ------------------------------------------------------

def test_daemon_ps_and_stop(fw):
    rc, out = fw.run("/bin/busybox", "httpd", "-p", "80", "-h", "/www")
    assert rc == 0 and "still running in the background" in out
    rc, out = fw.re_emu("--ps", fw.root)
    assert "httpd -p 80" in out
    rc, out = fw.re_emu("--stop", fw.root)
    assert "stopped 1 program(s)" in out
    rc, out = fw.re_emu("--ps", fw.root)
    assert "nothing from" in out


def test_tcp_port_is_relayed_to_loopback_only(fw):
    fw.run("/bin/busybox", "httpd", "-p", "80", "-h", "/www", check=0)
    ports = fw.ports()
    assert "80" in ports, ports
    addr, port = ports["80"]
    assert addr == "127.0.0.1"
    assert port != 80                                           # a low port: moved up
    assert http_get(port) == "hello from the firmware\n"
    assert listening_on(port) == {"127.0.0.1"}


def test_udp_port_is_relayed_both_ways(fw):
    fw.run("/bin/udpecho", "5353", check=0)
    ports = fw.ports()
    assert "5353/udp" in ports, ports
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        for msg in (b"ping-1", b"", b"ping-3"):                 # an empty datagram is one too
            s.sendto(msg, ("127.0.0.1", ports["5353/udp"][1]))
            assert s.recv(100) == msg
    finally:
        s.close()


def test_second_run_joins_the_first_ones_network(fw):
    fw.run("/bin/busybox", "httpd", "-p", "80", "-h", "/www", check=0)
    fw.ports()
    rc, out = fw.run("/bin/busybox", "wget", "-q", "-O", "-", "http://127.0.0.1:80/index.html")
    assert "joining this rootfs's network namespace" in out
    assert rc == 0 and "hello from the firmware" in out


def test_no_network_in_or_out_of_the_box(fw):
    """Its network is its own: this machine's loopback services aren't there."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        rc, out = fw.run("/bin/busybox", "sh", "-c",
                         "busybox nc -w 2 127.0.0.1 %d </dev/null && echo reached-the-host" % srv.getsockname()[1])
        assert "reached-the-host" not in out
    finally:
        srv.close()


def test_expose_then_a_plain_run_is_not_exposed(fw):
    """A relay started with --expose lingers for the next run to find; one
    without --expose must not be served by it (it was, on every interface,
    while re-emu said 127.0.0.1)."""
    rc, out = fw.run("--expose", "--", "/bin/busybox", "true")
    assert "relayed to 0.0.0.0 (--expose)" in out
    rc, out = fw.run("/bin/busybox", "httpd", "-p", "80", "-h", "/www")
    assert rc == 0
    ports = fw.ports()
    assert ports["80"][0] == "127.0.0.1", ports
    http_get(ports["80"][1])
    assert listening_on(ports["80"][1]) == {"127.0.0.1"}


def test_expose_does_not_take_running_programs_ports_away(fw):
    """... but while programs are running, they keep the relay they have,
    and re-emu says so."""
    fw.run("/bin/busybox", "httpd", "-p", "80", "-h", "/www", check=0)
    ports = fw.ports()
    rc, out = fw.run("--expose", "--", "/bin/busybox", "true")
    assert "stay relayed to 127.0.0.1" in out
    assert listening_on(ports["80"][1]) == {"127.0.0.1"}
    assert http_get(ports["80"][1]) == "hello from the firmware\n"


def test_expose_binds_every_interface(fw):
    fw.run("--expose", "--", "/bin/busybox", "httpd", "-p", "80", "-h", "/www", check=0)
    ports = fw.ports()
    assert ports["80"][0] == "0.0.0.0"
    http_get(ports["80"][1])
    assert listening_on(ports["80"][1]) == {"0.0.0.0"}


def test_port_shift(fw):
    fw.run("--port-shift", "20000", "--", "/bin/busybox", "httpd", "-p", "81", "-h", "/www", check=0)
    ports = fw.ports()
    assert 20081 <= ports["81"][1] < 20091                      # the next free one from there
    assert http_get(ports["81"][1]) == "hello from the firmware\n"


def test_nothing_is_left_holding_the_namespace(fw):
    """Each run puts a placeholder in a namespace it joins, so the relay
    stays for it: gone again once the run is over."""
    fw.run("/bin/busybox", "true", check=0)
    fw.run("/bin/busybox", "true", check=0)                     # joins the first one's
    out = subprocess.run(["pgrep", "-af", "sleep 120"], capture_output=True, text=True).stdout
    holders = [l for l in out.splitlines() if "nsenter" in l or l.rstrip().endswith("sleep 120")]
    mine = []
    for l in holders:
        pid = l.split()[0]
        try:
            if os.readlink("/proc/%s/cwd" % pid).startswith(os.path.dirname(fw.root)):
                mine.append(l)
        except OSError:
            pass
    assert not mine


# -- the relays, where they went wrong before -------------------------------------

def test_runs_straight_after_one_another_each_get_their_ports(fw):
    """Start, fetch, stop, at once again: each run meets the relays of the
    one before, on their way out. (A run could join a namespace whose relay
    then left, or count on an outer relay that then timed out.)"""
    for i in range(4):
        rc, out = fw.run("/bin/busybox", "httpd", "-p", "80", "-h", "/www")
        assert rc == 0, out
        ports = fw.ports()
        assert "80" in ports, "run %d: %s\n%s" % (i, ports, out)
        assert http_get(ports["80"][1]) == "hello from the firmware\n"
        fw.stop()
    assert os.path.exists(fw.state("sock", "outer.wait"))       # the later ones asked the relay to stay


def test_port_that_cannot_be_offered_is_not_listed_and_is_tried_again(fw):
    """Ten ports from the one wanted are taken: nothing to offer it on. It
    was listed all the same, as "-> 127.0.0.1:0", and never tried again."""
    blockers, base = [], 0
    for base in range(42000, 60000, 137):
        try:
            for p in range(base, base + 10):
                s = socket.socket()
                s.bind(("127.0.0.1", p))
                s.listen(1)
                blockers.append(s)
            break
        except OSError:
            for s in blockers:
                s.close()
            blockers = []
    assert len(blockers) == 10
    try:
        fw.run("--port-shift", str(base - 81), "--", "/bin/busybox", "httpd", "-p", "81", "-h", "/www", check=0)
        end = time.time() + 20
        while "not relayed" not in open(fw.state("net.log")).read():
            assert time.time() < end, open(fw.state("net.log")).read()
            time.sleep(0.3)
        rc, out = fw.re_emu("--ps", fw.root)
        assert "81 ->" not in out and ":0" not in out, out
        blockers.pop(3).close()                                 # one comes free
        end = time.time() + 20
        while True:
            rc, out = fw.re_emu("--ps", fw.root)
            if "81 -> 127.0.0.1:%d" % (base + 3) in out:
                break
            assert time.time() < end, out
            time.sleep(0.5)
        assert http_get(base + 3) == "hello from the firmware\n"
    finally:
        for s in blockers:
            s.close()


# -- the whole firmware: --boot ----------------------------------------------------

def script(fw, path, text):
    p = os.path.join(fw.root, path.lstrip("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)
    os.chmod(p, 0o755)


def test_boot_runs_rcS_and_keeps_its_daemons(fw):
    script(fw, "/etc/init.d/rcS", "#!/bin/sh\necho from-rcS\necho booted > /tmp/boot-marker\n"
                                  "/bin/busybox httpd -p 80 -h /www\n")
    rc, out = fw.re_emu("--boot", fw.root)
    assert rc == 0 and "boot: done" in out, out
    assert "from-rcS" in open(fw.state("boot.log")).read()
    assert open(fw.state("tmp", "boot-marker")).read() == "booted\n"
    ports = fw.ports()
    assert http_get(ports["80"][1]) == "hello from the firmware\n"


def test_boot_runs_rc_d_in_order_and_skips_what_it_is_told_to(fw):
    for name in ("S10first", "S20second", "S30third"):
        script(fw, "/etc/rc.d/" + name, "#!/bin/sh\necho %s-$1 >> /tmp/order\n" % name)
    rc, out = fw.re_emu("--boot", "--boot-skip", "second", fw.root)
    assert rc == 0, out
    assert "second: skipped (--boot-skip)" in out
    assert open(fw.state("tmp", "order")).read() == "S10first-start\nS30third-start\n"


def test_boot_stops_a_script_that_never_ends(fw):
    script(fw, "/etc/rc.d/S10stuck", "#!/bin/sh\nwhile :; do sleep 1; done\n")
    script(fw, "/etc/rc.d/S20after", "#!/bin/sh\necho after > /tmp/after\n")
    rc, out = fw.re_emu("--boot", "--boot-timeout", "2", fw.root)
    assert "stuck: still busy after 2s, stopped" in out, out
    assert open(fw.state("tmp", "after")).read() == "after\n"


def test_boot_with_nothing_to_run(fw):
    rc, out = fw.re_emu("--boot", fw.root)
    assert rc != 0 and "found no /etc/rc.d/S*, rcS or /etc/inittab" in out


# -- a debugger: -g -----------------------------------------------------------------

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_for(log, text, proc, wait=30):
    end = time.time() + wait
    while text not in open(log, errors="replace").read():
        assert proc.poll() is None, open(log, errors="replace").read()
        assert time.time() < end, open(log, errors="replace").read()
        time.sleep(0.2)


def gdb():
    for g in ("gdb-multiarch", "gdb"):
        if shutil.which(g):
            return g
    pytest.skip("needs gdb-multiarch")


def test_g_waits_for_a_debugger_on_loopback_and_runs_under_it(fw):
    g = gdb()
    port = free_port()
    proc, log = fw.spawn("-g", str(port), fw.root, "/bin/busybox", "echo", "ran-under-gdb")
    try:
        wait_for(log, "waiting for a debugger on 127.0.0.1:%d" % port, proc)
        assert "ran-under-gdb" not in open(log).read()          # stopped before its first instruction
        assert listening_on(port) == {"127.0.0.1"}              # QEMU's own -g would be every interface
        r = subprocess.run([g, "-nx", "-batch", "-ex", "target remote 127.0.0.1:%d" % port,
                            "-ex", "info registers rip", "-ex", "continue"],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        assert re.search(r"rip\s+0x[0-9a-f]+", r.stdout), r.stdout + r.stderr
        assert proc.wait(timeout=30) == 0
        assert "ran-under-gdb" in open(log).read()
    finally:
        if proc.poll() is None:
            proc.kill()
    assert listening_on(port) == set()                          # and the relay is gone with it


def test_g_port_in_use_is_said(fw):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        rc, out = fw.run("-g", str(srv.getsockname()[1]), "--", "/bin/busybox", "echo", "ran-anyway")
        assert rc != 0 and "can't listen on 127.0.0.1" in out and "ran-anyway" not in out
    finally:
        srv.close()


def test_usage_without_arguments():
    r = subprocess.run(["bash", os.path.join(BIN, "re-emu")], capture_output=True, text=True)
    assert r.returncode == 2 and "re-emu [options] <rootfs> <binary>" in r.stdout
