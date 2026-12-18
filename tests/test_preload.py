"""lib/re-emu-preload.c, built for this machine and loaded into small programs
of this machine's own, in a bubblewrap box that has a /.re-emu. What is tested
is the library's logic; its per-CPU parts (system calls, signal frames) are
exercised only for this machine's CPU here.
"""
import os
import re
import signal

import pytest


def died_of(r, sig):
    """Did the program die of SIG? (bubblewrap passes that on as 128+SIG)"""
    return r.returncode in (-sig, 128 + sig)


# -- settings: the environment, or /.re-emu/env -----------------------------------

@pytest.mark.parametrize("how", ["open", "fopen", "access"])
def test_proc_node_from_the_environment(box, progs, how):
    box.write("proc/vendor/node", "from-the-overlay\n")
    r = box.run([progs("procread"), how, "/proc/vendor/node"], env={"RE_EMU_PROC": "1"})
    assert r.stdout.strip() in ("read: from-the-overlay", "there")


@pytest.mark.parametrize("how", ["open", "fopen", "access"])
def test_proc_node_with_an_empty_environment(box, progs, how):
    """A web server's CGI has no environment: the setting comes from
    /.re-emu/env. (It was read through the library's own open(), which asked
    for the setting before the file was in, and remembered "off".)"""
    box.write("proc/vendor/node", "from-the-overlay\n")
    box.write("env", "RE_EMU_SHIFT=8000\nRE_EMU_PROC=1\n")
    r = box.run([progs("procread"), how, "/proc/vendor/node"])
    assert r.stdout.strip() in ("read: from-the-overlay", "there")


def test_proc_other_nodes_stay_this_machines(box, progs):
    box.write("proc/vendor/node", "x\n")
    r = box.run([progs("procread"), "open", "/proc/self/comm"], env={"RE_EMU_PROC": "1"})
    assert r.stdout.strip() == "read: procread"


def test_proc_off_without_the_setting(box, progs):
    box.write("proc/vendor/node", "x\n")
    r = box.run([progs("procread"), "open", "/proc/vendor/node"])
    assert r.stdout.strip() == "missing"


def test_proc_net_of_a_pid_is_proc_net(box, progs):
    box.write("proc/net/arp", "overlay-arp\n")
    r = box.run([progs("procread"), "open", "/proc/self/net/arp"], env={"RE_EMU_PROC": "1"})
    assert r.stdout.strip() == "read: overlay-arp"


def test_loaded_marker_and_probe(box, progs):
    r = box.run([progs("procread"), "access", "/"], env={"RE_EMU_PROBE": "1",
                                                         "RE_EMU_LOADED": "/.re-emu/sock/loaded.1"})
    assert "[re-emu-preload-loaded]" in r.stderr
    assert os.path.exists(box.path("sock", "loaded.1"))


# -- NVRAM ------------------------------------------------------------------------

def test_nvram_values_misses_and_later_lines_win(box, progs):
    box.write("nvram.ini", "# defaults\nlan_ipaddr=192.168.1.1\nempty=\nlan_ipaddr=10.0.0.1\r\n")
    box.write("nvram.missing", "")
    r = box.run([progs("nvram"), "get", "lan_ipaddr", "empty", "nosuch", "nosuch"])
    assert r.stdout.splitlines() == ["lan_ipaddr=[10.0.0.1]", "empty=[]", "nosuch=[]", "nosuch=[]"]
    assert r.stderr.count("[nvram] MISS: nosuch") == 1          # once a run
    assert box.read("nvram.missing") == "nosuch\n"


def test_nvram_set_then_get(box, progs):
    box.write("nvram.ini", "wan_proto=dhcp\n")
    r = box.run([progs("nvram"), "setget", "wan_proto", "pppoe"])
    assert r.stdout.strip() == "wan_proto=[pppoe]"


def test_nvram_file_named_in_the_settings(box, progs):
    box.write("other.ini", "k=from-other\n")
    box.write("env", "NVRAM_INI=/.re-emu/other.ini\n")
    r = box.run([progs("nvram"), "get", "k"])
    assert r.stdout.strip() == "k=[from-other]"


# -- staying in the programs a program starts ---------------------------------------

@pytest.mark.parametrize("how", ["execve", "execle", "execvp", "execlp"])
def test_library_stays_when_a_program_starts_another_with_its_own_environment(box, progs, how):
    """As a web server starts its CGI. (LD_PRELOAD went with the rest of the
    environment, and the library with it.)"""
    box.write("nvram.ini", "k=still-here\n")
    nv = progs("nvram")
    target = nv if how in ("execve", "execle") else os.path.basename(nv)
    r = box.run([progs("execenv"), how, target, "get", "k"], env={"PATH": os.path.dirname(nv)})
    assert r.stdout.strip() == "k=[still-here]", r.stdout + r.stderr


def test_an_ld_preload_the_program_chose_is_left_alone(box, progs):
    r = box.run([progs("execenv"), "other", progs("nvram"), "get", "k"])
    assert r.stdout.strip() == "no nvram functions"


def test_exec_of_something_missing_still_fails_properly(box, progs):
    r = box.run([progs("execenv"), "execvp", "no-such-program-anywhere", "x", "y"], env={"PATH": "/bin"})
    assert r.returncode == 1 and "No such file or directory" in r.stderr


def test_shell_still_runs_programs_and_scripts_by_name(box):
    """The shell's own PATH search and "not an executable: a script" case go
    through the library's execvp now."""
    box.write("tool", "echo from-a-script-without-a-first-line\n")
    os.chmod(box.path("tool"), 0o755)
    r = box.run(["/bin/sh", "-c", "echo one | cat; tool; ls /.re-emu/tool"], env={"PATH": "/.re-emu:/usr/bin:/bin"})
    assert r.stdout.splitlines() == ["one", "from-a-script-without-a-first-line", "/.re-emu/tool"], r.stdout + r.stderr


# -- bind -------------------------------------------------------------------------

def test_bind_any_goes_to_loopback(box, progs):
    r = box.run([progs("bindprobe"), "0.0.0.0", "0"])
    assert re.fullmatch(r"bound 127\.0\.0\.1:\d+", r.stdout.strip()), r.stdout + r.stderr


def test_bind_expose_keeps_the_address(box, progs):
    r = box.run([progs("bindprobe"), "0.0.0.0", "0"], env={"RE_EMU_BIND": "expose"})
    assert r.stdout.startswith("bound 0.0.0.0:")


def test_bind_low_port_moves_up(box, progs):
    # "low" set high, so the port moved is one nobody needs root for
    r = box.run([progs("bindprobe"), "127.0.0.1", "31007"],
                env={"RE_EMU_LOWPORT": "32000", "RE_EMU_SHIFT": "10000"})
    assert r.stdout.strip() == "bound 127.0.0.1:41007", r.stdout + r.stderr
    assert "[re-emu] bind 127.0.0.1:31007 -> 127.0.0.1:41007" in r.stderr


def test_bind_in_its_own_namespace_is_left_alone(box, progs):
    r = box.run([progs("bindprobe"), "0.0.0.0", "0"], env={"RE_EMU_BIND": "netns"})
    assert r.stdout.startswith("bound 0.0.0.0:")


def test_bind_missing_address_in_its_own_namespace_goes_to_loopback(box, progs):
    r = box.run([progs("bindprobe"), "192.0.2.77", "0"], env={"RE_EMU_BIND": "netns"})
    assert r.stdout.startswith("bound 127.0.0.1:"), r.stdout + r.stderr


# -- every program the firmware starts ---------------------------------------------

EXEC = {"RE_EMU_EXEC_LOG": "/.re-emu/exec.log", "RE_EMU_EXEC_JSON": "/.re-emu/exec.jsonl",
        "RE_EMU_INJECT_MARK": "reemuinj"}


def log_lines(box, needle):
    return [l for l in box.read("exec.log").splitlines() if needle in l]


def test_exec_log_has_every_program(box):
    box.write("exec.log", "")
    box.write("exec.jsonl", "")
    box.run(["/bin/sh", "-c", "/bin/echo one; /bin/echo 'two words'"], env=EXEC)
    assert log_lines(box, "/bin/echo one")
    assert log_lines(box, "/bin/echo 'two words'")
    import json
    recs = [json.loads(l) for l in box.read("exec.jsonl").splitlines()]
    assert ["/bin/echo", "two words"] in [r["argv"] for r in recs]
    assert all({"t", "pid", "ppid", "uid", "cwd", "argv"} <= set(r) for r in recs)


@pytest.mark.parametrize("command", [
    "echo hi; reemuinj",
    "echo hi | reemuinj",
    "true && reemuinj",
    "echo `reemuinj`",
    "echo $(reemuinj)",
    "echo hi\nreemuinj",
])
def test_injection_marker_run_as_a_command(box, command):
    box.write("exec.log", "")
    box.run(["/bin/sh", "-c", command], env=EXEC)
    marked = [l for l in box.read("exec.log").splitlines() if l.startswith("!! ")]
    assert marked, box.read("exec.log")


@pytest.mark.parametrize("command", [
    "echo reemuinj",
    "echo 'x; reemuinj'",
    "echo x\\; reemuinj",
])
def test_injection_marker_only_an_argument(box, command):
    box.write("exec.log", "")
    box.run(["/bin/sh", "-c", command], env=EXEC)
    lines = box.read("exec.log").splitlines()
    assert not [l for l in lines if l.startswith("!! ")], lines
    assert [l for l in lines if l.startswith("!  ")], lines


# -- crash reports ----------------------------------------------------------------

TRIAGE = {"RE_EMU_TRIAGE": "1", "RE_EMU_CRASH_DIR": "/.re-emu/crash"}


def test_crash_report_null_pointer(box, progs):
    r = box.run([progs("crash"), "null"], env=TRIAGE)
    assert died_of(r, signal.SIGSEGV)                      # it still dies of the signal
    assert "crash report: " in r.stderr and "SIGSEGV" in r.stderr
    assert "a NULL pointer" in r.stderr
    assert re.search(r"pc\s+0x[0-9a-f]+: crash[ +]", r.stderr), r.stderr
    saved = os.listdir(box.path("crash"))
    assert len(saved) == 1 and re.fullmatch(r"crash-\d+-11\.txt", saved[0])
    assert "a NULL pointer" in box.read(os.path.join("crash", saved[0]))


def test_crash_report_abort(box, progs):
    r = box.run([progs("crash"), "abort"], env=TRIAGE)
    assert died_of(r, signal.SIGABRT)
    assert "SIGABRT" in r.stderr


def test_crash_report_of_a_signal_someone_sent_has_no_address(box):
    """kill -SEGV: there is no faulting address (what was printed as one
    was the sender's pid)."""
    r = box.run(["/bin/sh", "-c", "kill -SEGV $$"], env=TRIAGE)
    assert died_of(r, signal.SIGSEGV)
    assert "sent by kill()" in r.stderr and "    address  " not in r.stderr


def test_no_report_without_the_setting(box, progs):
    r = box.run([progs("crash"), "null"])
    assert died_of(r, signal.SIGSEGV)
    assert "crash report" not in r.stderr and not os.listdir(box.path("crash"))


# -- --malloc-guard ------------------------------------------------------------------

GUARD = dict(TRIAGE, RE_EMU_MALLOC_GUARD="on")


def test_guard_leaves_a_correct_program_alone(guard_box, progs):
    r = guard_box.run([progs("heap"), "ok"], env=GUARD)
    assert r.returncode == 0 and r.stdout.strip() == "survived", r.stderr


def test_guard_overflow_faults_at_the_first_byte(guard_box, progs):
    r = guard_box.run([progs("heap"), "overflow"], env=GUARD)
    assert died_of(r, signal.SIGSEGV), r.stdout + r.stderr
    assert "1 byte past the end (offset +13) of a 13-byte allocation" in r.stderr, r.stderr


def test_overflow_by_one_goes_unnoticed_without_the_guard(box, progs):
    """Why the guard exists: the same program, plain, runs to the end."""
    r = box.run([progs("heap"), "overflow"], env=TRIAGE)
    assert r.returncode == 0 and r.stdout.strip() == "survived"


def test_guard_underflow(guard_box, progs):
    r = guard_box.run([progs("heap"), "underflow"], env=dict(GUARD, RE_EMU_MALLOC_GUARD="underflow"))
    assert died_of(r, signal.SIGSEGV), r.stdout + r.stderr
    assert "1 byte before the start (offset -1) of a 13-byte allocation" in r.stderr, r.stderr


def test_guard_use_after_free(guard_box, progs):
    r = guard_box.run([progs("heap"), "uaf"], env=GUARD)
    assert died_of(r, signal.SIGSEGV), r.stdout + r.stderr
    assert "USE AFTER FREE" in r.stderr and "freed at" in r.stderr, r.stderr


def test_guard_double_free(guard_box, progs):
    r = guard_box.run([progs("heap"), "double"], env=GUARD)
    assert died_of(r, signal.SIGABRT), r.stdout + r.stderr
    assert "malloc-guard: double free" in r.stderr
    assert "the last" in r.stderr and "allocator operations" in r.stderr
