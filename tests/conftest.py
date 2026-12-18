"""Shared pieces for re-emu's tests.

Nothing here touches ~/.re-tools or ~/.cache: every test session gets an
installation of its own (RE_ROOT) and a cache of its own, made from this
checkout. No firmware is needed: the launcher tests run on a scratch root
filesystem built from this machine's static busybox and a few small C
programs (tests/progs).
"""
import importlib.util
import os
import re
import shutil
import subprocess
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, "lib")
BIN = os.path.join(REPO, "bin")
PROGS = os.path.join(REPO, "tests", "progs")
PRELOAD_SRC = os.path.join(LIB, "re-emu-preload.c")

# The flags bin/re-emu builds the library with.
PRELOAD_FLAGS = ["-O2", "-fPIC", "-shared", "-nostdlib", "-ffreestanding", "-fno-builtin",
                 "-fno-stack-protector", "-fuse-ld=lld",
                 "-Wl,-init=re_emu_loaded", "-Wl,-fini=re_emu_fini"]


def load_helper(name):
    """One of lib/re-emu-*.py as a module (their names aren't importable)."""
    path = os.path.join(LIB, name)
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").replace(".py", ""), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def need(*tools):
    missing = [t for t in tools if not shutil.which(t)]
    if missing:
        pytest.skip("needs " + ", ".join(missing))


def is_static(path):
    out = subprocess.run(["file", "-L", path], capture_output=True, text=True).stdout
    return "static" in out


def cc(src, out, *flags):
    """Build one of tests/progs with this machine's C compiler."""
    need("cc")
    r = subprocess.run(["cc", "-O0", "-fno-builtin", "-o", out, os.path.join(PROGS, src), *flags],
                       capture_output=True, text=True)
    if r.returncode != 0:
        if "-static" in flags:
            pytest.skip("can't link statically here (no static libc?): " + r.stderr.strip()[-200:])
        raise AssertionError("cc %s failed:\n%s" % (src, r.stderr))
    return out


# -- the preload library, built for this machine ---------------------------------

@pytest.fixture(scope="session")
def preload_so(tmp_path_factory):
    """{"plain": path, "guard": path}: the library for this machine's CPU."""
    need("clang", "ld.lld")
    d = tmp_path_factory.mktemp("preload")
    out = {}
    for name, extra in (("plain", []), ("guard", ["-DRE_EMU_MALLOC_GUARD"])):
        so = str(d / ("preload-%s.so" % name))
        subprocess.run(["clang", *PRELOAD_FLAGS, *extra, "-o", so, PRELOAD_SRC], check=True)
        out[name] = so
    return out


class Box:
    """A bubblewrap box with a /.re-emu of its own: where the library looks
    for its settings file, NVRAM values and /proc stand-ins. Programs are
    this machine's own (the library is built for it)."""

    def __init__(self, state, so):
        self.state = str(state)
        self.so = so
        shutil.copy(so, os.path.join(self.state, "preload.so"))
        for d in ("proc", "crash", "sock"):
            os.makedirs(os.path.join(self.state, d), exist_ok=True)

    def path(self, *parts):
        return os.path.join(self.state, *parts)

    def write(self, name, text):
        p = self.path(name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def read(self, name):
        try:
            with open(self.path(name), errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def run(self, argv, env=None, timeout=30):
        """Run ARGV with the library preloaded and only ENV in its
        environment (so "no environment" really is none)."""
        cmd = ["bwrap", "--die-with-parent"]
        for d in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/alternatives"):
            if os.path.exists(d):
                cmd += ["--ro-bind", d, d]
        cmd += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        prog = os.path.dirname(argv[0])         # a test program built outside the box
        if not prog.startswith(("/usr/", "/bin", "/sbin", "/lib")):
            cmd += ["--ro-bind", prog, prog]
        cmd += ["--bind", self.state, "/.re-emu",
                "/usr/bin/env", "-i", "LD_PRELOAD=/.re-emu/preload.so"]
        cmd += ["%s=%s" % kv for kv in (env or {}).items()]
        return subprocess.run(cmd + list(argv), capture_output=True, text=True, errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL)


@pytest.fixture(scope="session")
def bwrap_ok():
    need("bwrap")
    r = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True)
    if r.returncode != 0:
        pytest.skip("bubblewrap can't make a box here (no unprivileged user namespaces?)")


@pytest.fixture
def box(tmp_path, preload_so, bwrap_ok):
    return Box(tmp_path, preload_so["plain"])


@pytest.fixture
def guard_box(tmp_path, preload_so, bwrap_ok):
    return Box(tmp_path, preload_so["guard"])


@pytest.fixture(scope="session")
def progs(tmp_path_factory):
    """tests/progs built dynamically, for the library tests: name -> path."""
    d = tmp_path_factory.mktemp("progs")
    built = {}

    def get(name):
        if name not in built:
            built[name] = cc(name + ".c", str(d / name), "-ldl")
        return built[name]
    return get


# -- the launcher, on a scratch root filesystem -----------------------------------

@pytest.fixture(scope="session")
def re_env(tmp_path_factory):
    """Environment for bin/re-emu: its own RE_ROOT (this checkout's lib/) and cache."""
    base = tmp_path_factory.mktemp("install")
    root = base / "re-tools"
    shutil.copytree(LIB, root / "re-emu", ignore=shutil.ignore_patterns("__pycache__"))
    env = dict(os.environ)
    env.update(RE_ROOT=str(root), XDG_CACHE_HOME=str(base / "cache"))
    return env


@pytest.fixture(scope="session")
def static_progs(tmp_path_factory):
    """tests/progs built statically, to run inside the scratch rootfs."""
    d = tmp_path_factory.mktemp("static")
    return {n: cc(n + ".c", str(d / n), "-static") for n in ("udpecho", "fuzzme")}


def launcher_usable():
    """Can bin/re-emu run something contained on this machine?"""
    for t in ("unshare", "nsenter", "qemu-x86_64", "busybox", "python3", "file"):
        if not shutil.which(t):
            return "needs " + t
    if not is_static(shutil.which("qemu-x86_64")):
        return "needs a statically linked qemu-x86_64 (qemu-user-static)"
    if not is_static(shutil.which("busybox")):
        return "needs a statically linked busybox (busybox-static)"
    if subprocess.run(["unshare", "--user", "--map-root-user", "--mount", "--net", "true"],
                      capture_output=True).returncode != 0:
        return "this machine doesn't allow unprivileged user namespaces"
    return ""


class Firmware:
    """A scratch rootfs and bin/re-emu runs on it."""

    def __init__(self, root, env):
        self.root = str(root)
        self.env = env
        self.n = 0

    def state(self, *parts):
        return os.path.join(self.root, ".re-emu", *parts)

    def re_emu(self, *args, timeout=90, check=None):
        """Run bin/re-emu ARGS. Output goes to a file, never a pipe: a daemon
        the run leaves behind inherits it, and a pipe would never close."""
        self.n += 1
        log = os.path.join(os.path.dirname(self.root), "run-%d.log" % self.n)
        with open(log, "w") as f:
            p = subprocess.run(["bash", os.path.join(BIN, "re-emu"), *args], env=self.env,
                               stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                               timeout=timeout, cwd=os.path.dirname(self.root))
        out = open(log, errors="replace").read()
        if check is not None:
            assert p.returncode == check, "re-emu %s: exit %d, wanted %d\n%s" % (
                " ".join(args), p.returncode, check, out)
        return p.returncode, out

    def spawn(self, *args):
        """bin/re-emu ARGS, left running: (the process, its log file)."""
        self.n += 1
        log = os.path.join(os.path.dirname(self.root), "run-%d.log" % self.n)
        f = open(log, "w")
        p = subprocess.Popen(["bash", os.path.join(BIN, "re-emu"), *args], env=self.env,
                             stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                             cwd=os.path.dirname(self.root))
        f.close()
        return p, log

    def run(self, *args, **kw):
        """re-emu OPTIONS... <this rootfs> PROGRAM ARGS... : give the options
        first, then "--", then the program and its arguments."""
        args = list(args)
        cut = args.index("--") if "--" in args else 0
        opts, prog = (args[:cut], args[cut + 1:]) if "--" in args else ([], args)
        return self.re_emu(*opts, self.root, *prog, **kw)

    def ports(self, wait=15):
        """{"80": ("127.0.0.1", 8080), "5353/udp": ...} as --ps gives them,
        waiting for the relay to have offered at least one."""
        end = time.time() + wait
        found = {}
        while time.time() < end:
            _, out = self.re_emu("--ps", self.root)
            found = {m.group(1): (m.group(2), int(m.group(3)))
                     for m in re.finditer(r"^\s+(\S+) -> ([0-9.]+):(\d+)$", out, re.M)}
            if found:
                break
            time.sleep(0.3)
        return found

    def stop(self):
        self.re_emu("--stop", self.root)

    def settle(self, wait=40):
        """Wait until this rootfs's relays have gone (they linger so that a
        run straight after another finds them): a clean slate for a test
        that is about how a first run sets them up."""
        self.stop()
        end = time.time() + wait
        while time.time() < end:
            if not any(os.path.exists(self.state("sock", n)) for n in ("net.pid", "outer.pid")):
                return
            time.sleep(0.5)
        raise AssertionError("re-emu's relays for %s are still there after %ds" % (self.root, wait))


@pytest.fixture
def fw(tmp_path, re_env, static_progs):
    why = launcher_usable()
    if why:
        pytest.skip(why)
    root = tmp_path / "fw"
    for d in ("bin", "tmp", "var", "proc", "sys", "dev", "etc", "www"):
        (root / d).mkdir(parents=True)
    shutil.copy(shutil.which("busybox"), root / "bin" / "busybox")
    os.symlink("busybox", root / "bin" / "sh")
    for name, path in static_progs.items():
        shutil.copy(path, root / "bin" / name)
    (root / "www" / "index.html").write_text("hello from the firmware\n")
    f = Firmware(root, re_env)
    yield f
    f.stop()


# -- real firmware (tests/test_firmware.py) ---------------------------------------
# RE_EMU_TEST_FIRMWARE names a folder of extracted firmware. Every root
# filesystem in it (a folder with bin/busybox and lib/) is tested, on a copy:
# the originals are only read.

def firmware_roots():
    top = os.environ.get("RE_EMU_TEST_FIRMWARE", "")
    if not top or not os.path.isdir(top):
        return []
    top = os.path.realpath(top)
    found = []
    for d, dirs, _ in os.walk(top):
        dirs[:] = sorted(x for x in dirs if x not in (".re-emu", ".claude", ".git"))
        if d.count(os.sep) - top.count(os.sep) > 8:
            dirs[:] = []
            continue
        bb = os.path.join(d, "bin", "busybox")
        if os.path.isdir(os.path.join(d, "lib")) and (os.path.isfile(bb) or os.path.islink(bb)):
            found.append(d)
            dirs[:] = []                        # not into the rootfs itself
    return found


def firmware_id(path):
    """A short name for a rootfs: the first folder under the firmware folder
    that says which image it is."""
    top = os.path.realpath(os.environ.get("RE_EMU_TEST_FIRMWARE", ""))
    parts = [p for p in os.path.relpath(path, top).split(os.sep) if p not in ("extracted",)]
    name = re.sub(r"(\.bin|\.img|\.zip)?_extract$", "", parts[0])
    return re.sub(r"[^A-Za-z0-9.]+", "-", name).strip("-")[:40]


# -- AFL++ (tests of --fuzz) --------------------------------------------------------

def afl_dir(cpu):
    """A folder with afl-fuzz and AFL++'s QEMU for CPU, as re-emu --build-afl
    makes it: $RE_EMU_TEST_AFL, ~/.cache/re-emu-tests/afl, ~/.re-tools/afl."""
    for d in (os.environ.get("RE_EMU_TEST_AFL"),
              os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "re-emu-tests", "afl"),
              os.path.expanduser("~/.re-tools/afl")):
        if d and os.access(os.path.join(d, "afl-qemu-trace-" + cpu), os.X_OK) \
                and os.access(os.path.join(d, "src", "afl-fuzz"), os.X_OK):
            return d
    return None


def fuzz_until_crash(fw, cpu, tmp_path, seed, seconds=120):
    """re-emu --fuzz on /bin/fuzzme of FW until AFL++ has a crash (or SECONDS
    pass): (the crashing inputs, afl-fuzz's output)."""
    afl = afl_dir(cpu)
    if not afl:
        pytest.skip("no AFL++ built for %s (re-emu --build-afl %s)" % (cpu, cpu))
    link = os.path.join(fw.env["RE_ROOT"], "afl")
    if not os.path.lexists(link):
        os.symlink(afl, link)
    seeds, out_dir = tmp_path / "seeds", tmp_path / "findings"
    seeds.mkdir()
    (seeds / "one").write_bytes(seed)
    env = dict(fw.env, AFL_NO_UI="1", AFL_BENCH_UNTIL_CRASH="1", AFL_NO_AFFINITY="1",
               AFL_I_DONT_CARE_ABOUT_MISSING_CRASHES="1", AFL_SKIP_CPUFREQ="1")
    log = tmp_path / "afl.log"
    try:
        with open(log, "w") as f:
            subprocess.run(["bash", os.path.join(BIN, "re-emu"), "--fuzz", "-i", str(seeds), "-o", str(out_dir),
                            "--afl", "-V", "--afl", str(seconds), fw.root, "/bin/fuzzme"],
                           env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                           timeout=seconds + 180)
    finally:
        os.unlink(link)
    crashes = out_dir / "default" / "crashes"
    found = [(crashes / n).read_bytes() for n in sorted(os.listdir(crashes)) if n.startswith("id:")] \
        if crashes.is_dir() else []
    return found, log.read_text(errors="replace")
