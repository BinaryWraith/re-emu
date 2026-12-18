#!/usr/bin/env python3
"""re-emu-net.py - the firmware's own network, reachable from this machine.

re-emu runs firmware programs in a network namespace of their own: they see
only a loopback interface, can bind any port (80 included, as on the device)
and can't reach or be reached from your network. Two small relays make their
services usable from here anyway:

  inner STATE        runs inside that namespace. Watches it for listening TCP
                     ports and bound UDP ports, and offers each one as a Unix
                     socket, STATE/sock/tcp-PORT or STATE/sock/udp-PORT,
                     through to the port. Every later re-emu run on the same
                     rootfs joins this namespace (its pid is
                     STATE/sock/net.pid), so daemons started one by one can
                     talk to each other as on the device. It leaves once no
                     firmware program is left in the namespace.
  outer STATE SHIFT ADDR
                     runs on this machine. For every STATE/sock/tcp-PORT or
                     udp-PORT, listens on ADDR (127.0.0.1, or 0.0.0.0 with
                     --expose) at PORT, or PORT+SHIFT below 1024, and passes
                     the traffic through.
                     Leaves when the inner relay has gone.

UDP has no connections, so each address that sends to a UDP port gets a
session of its own (a SOCK_SEQPACKET connection, one datagram per message):
the inner relay sends from a socket of that session, and what comes back to
that socket goes back to that address. A session ends after a minute of
silence. Ports in the kernel's ephemeral range are left out: those are the
sockets a program sends its own requests from, not services.

  up [SPEC]          brings up loopback in a new namespace and, with SPEC
                     (see lan-guess), the router's LAN interfaces: a bridge
                     (or else a dummy interface) with the router's address,
                     so programs that look up br-lan or bind 192.168.0.1 find
                     them. Without the bridge or dummy kernel module the
                     address goes on loopback instead.
  lan-guess ROOTFS [NVRAM_INI]
                     prints the LAN as SPEC, NAME=ADDRESS/BITS[@MAC][,...],
                     from OpenWrt's /etc/config/network (TP-Link and other
                     OpenWrt-based firmware) or else NVRAM (lan_ifname,
                     lan_ipaddr, lan_netmask, lan_hwaddr), with where it
                     came from on stderr.

Neither relay depends on the firmware: static programs, and loaders that ignore
LD_PRELOAD (TP-Link's Realtek uClibc), are contained the same way.
"""
import os
import re
import selectors
import socket
import stat
import sys
import threading
import time

POLL = 0.3


def pump(a, b, last=None):
    """A's bytes to B until A says it's done. That is passed on as the same
    half-close (B hears "no more", and can still answer): a client that sends
    its request and shuts its writing side still gets the reply. Only an
    error ends both directions. LAST[0]: when bytes last went through."""
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
            if last is not None:
                last[0] = time.time()
    except OSError:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def splice(a, b):
    last = [time.time()]
    t = threading.Thread(target=pump, args=(b, a, last), daemon=True)
    t.start()
    pump(a, b)
    # The other direction: until it's done too. A reply still coming is
    # never cut; one that has said nothing for 5 minutes is given up on.
    while t.is_alive() and time.time() - last[0] < TCP_IDLE:
        t.join(5)
    a.close()
    b.close()


def relay_name(n):
    """Is N one of the inner relay's sockets, tcp-PORT or udp-PORT? The
    firmware can write in this folder: only a real socket by a real port's
    name counts, never a link to one somewhere else on this machine."""
    if n[:4] not in ("tcp-", "udp-") or not (n[4:].isascii() and n[4:].isdigit()) or len(n) > 9:
        return False
    if not 0 < int(n[4:]) < 65536:
        return False
    try:
        return stat.S_ISSOCK(os.lstat(n).st_mode)
    except OSError:
        return False


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_pid(path):
    try:
        return int(open(path).read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0


def write_file(dirfd, name, text):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644, dir_fd=dirfd)
    with os.fdopen(fd, "w") as f:
        f.write(text)


# -- inner: in the firmware's namespace -------------------------------------

UDP_IDLE = 60
# The outer relay connects to the inner one's sockets in its one loop. The
# real ones answer at once; a socket the firmware put there under such a name
# and never accepts on would hold every port up, so: not for long.
CONNECT_WAIT = 2
TCP_IDLE = 300                              # a half-closed connection with nothing coming back


def _addr(fam, hexaddr):
    raw = bytes.fromhex(hexaddr)
    if fam == socket.AF_INET:
        return socket.inet_ntop(fam, raw[::-1])          # 0.0.0.0: any (see upstream)
    words = [raw[i:i + 4][::-1] for i in range(0, 16, 4)]
    return socket.inet_ntop(fam, b"".join(words))


def ephemeral():
    try:
        lo, hi = open("/proc/sys/net/ipv4/ip_local_port_range").read().split()
        return int(lo), int(hi)
    except (OSError, ValueError):
        return 32768, 60999


def services():
    """{"tcp-PORT" or "udp-PORT": (family, address, port)}: every listening
    TCP socket here, and every UDP socket bound to a port outside the
    ephemeral range and not connected to anything."""
    found = {}
    lo, hi = ephemeral()
    for name, fam in (("tcp", socket.AF_INET), ("tcp6", socket.AF_INET6),
                      ("udp", socket.AF_INET), ("udp6", socket.AF_INET6)):
        try:
            lines = open("/proc/net/" + name).read().splitlines()[1:]
        except OSError:
            continue
        udp = name.startswith("udp")
        for line in lines:
            f = line.split()
            if len(f) < 4:
                continue
            addr_hex, port_hex = f[1].split(":")
            port = int(port_hex, 16)
            if udp:
                # 07: not connected; remote port 0 as well, to be sure.
                if f[3] != "07" or f[2].split(":")[1] != "0000" or not port or lo <= port <= hi:
                    continue
            elif f[3] != "0A":                        # 0A = LISTEN
                continue
            found.setdefault("%s-%d" % (name[:3], port), (fam, _addr(fam, addr_hex), port))
    return found


CLIENT_FILE = "clients"                     # in STATE/sock: IP@MAC lines (--client)


def _lan_v4():
    """The LAN's IPv4 addresses, from lan.spec (cwd: the sock folder)."""
    try:
        spec = open(LAN_FILE, errors="replace").read().strip()
    except OSError:
        return []
    out = []
    for item in filter(None, spec.split(",")):
        addr = item.partition("=")[2].partition("@")[0].partition("/")[0]
        if "." in addr:
            out.append(addr)
    return out


def upstream(fam, kind, addr, port, connect=True):
    """A socket to a service in the namespace. With --client, one the
    firmware sees as coming from that LAN client: bound to the client's
    address (IP_TRANSPARENT: it isn't one of the namespace's own), to the
    LAN address. Services on loopback only are reached from loopback."""
    s = socket.socket(fam, kind)
    target = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(addr, addr)   # any: loopback
    mapped = lan4 = False
    if fam == socket.AF_INET:
        try:
            first = open(CLIENT_FILE, errors="replace").read().split()[0].partition("@")[0]
        except (OSError, IndexError):
            first = ""
        lans = _lan_v4()
        if first and lans and (addr == "0.0.0.0" or addr in lans):
            try:
                s.setsockopt(socket.SOL_IP, 19, 1)          # IP_TRANSPARENT
                s.bind((first, 0))
                target = lans[0] if addr == "0.0.0.0" else addr
                lan4 = addr == "0.0.0.0"
            except OSError:
                s.close()
                s = socket.socket(fam, kind)
                target = "127.0.0.1" if addr == "0.0.0.0" else addr
    elif addr == "::":
        # A service on [::] takes IPv4 too (unless it asked for IPv6 only):
        # the same LAN client, as the IPv4-mapped address it would show up as.
        try:
            first = open(CLIENT_FILE, errors="replace").read().split()[0].partition("@")[0]
        except (OSError, IndexError):
            first = ""
        lans = _lan_v4()
        if first and lans:
            try:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                s.setsockopt(socket.SOL_IP, 19, 1)              # IP_TRANSPARENT
                s.bind(("::ffff:" + first, 0))
                target, mapped = "::ffff:" + lans[0], True
            except OSError:
                s.close()
                s = socket.socket(fam, kind)
    if not connect:
        return s, target
    try:
        s.connect((target, port))
    except OSError:
        if not mapped and not lan4:
            raise
        # IPv6 only after all, or the LAN interface has gone (the firmware
        # took it down): from loopback, where a service on "any" still is.
        s.close()
        s = socket.socket(fam, kind)
        s.connect(("::1" if mapped else "127.0.0.1", port))
    return s


def clients_up(spec, sockdir):
    """--client IP[@MAC],...: each in the LAN's neighbour (ARP) table, as a
    host the router has talked to, and routed back to this namespace so the
    relay can speak from it. SPEC "default": one at .100 of the LAN."""
    try:
        lan = open(os.path.join(sockdir, LAN_FILE)).read().strip().split(",")[0]
    except (OSError, IndexError):
        lan = ""
    ifname, _, rest = lan.partition("=")
    addr = rest.partition("@")[0]
    if not ifname or "." not in addr:
        print("[re-emu] network: --client needs a LAN interface (not with --no-lan)", file=sys.stderr)
        return
    if spec == "default":
        import ipaddress
        net = ipaddress.ip_interface(addr).network
        router = ipaddress.ip_interface(addr).ip
        hosts = [h for h in (net.network_address + 100, net.network_address + 101, net.network_address + 2)
                 if h in net and h != router and h != net.broadcast_address]
        if not hosts:
            return
        spec = "%s@02:72:65:65:6d:%02x" % (hosts[0], int(hosts[0]) & 0xff)
    # A run joining the namespace adds to the clients it has: the first one
    # stays the one relayed requests come from.
    try:
        lines = [l for l in open(os.path.join(sockdir, CLIENT_FILE)).read().split() if "@" in l]
    except OSError:
        lines = []
    for item in filter(None, spec.split(",")):
        ip, _, mac = item.partition("@")
        if not mac:
            mac = "02:72:65:65:6d:%02x" % (int(ip.split(".")[-1]) & 0xff)
        ok = _ip("neigh", "replace", ip, "lladdr", mac, "dev", ifname, "nud", "permanent")
        _ip("route", "replace", "local", ip + "/32", "dev", "lo", "table", "100")
        _ip("rule", "del", "to", ip + "/32", "lookup", "100")
        _ip("rule", "add", "to", ip + "/32", "lookup", "100", "pref", "100")
        known = [i for i, l in enumerate(lines) if l.partition("@")[0] == ip]
        if known:
            lines[known[0]] = "%s@%s" % (ip, mac)
        else:
            lines.append("%s@%s" % (ip, mac))
        print("[re-emu] network: LAN client %s (%s) in its ARP table%s%s" % (
            ip, mac, "" if ok else ": FAILED",
            "; requests relayed to its LAN services come from it" if lines[0].partition("@")[0] == ip else ""),
            file=sys.stderr)
    try:
        write_file(os.open(sockdir, os.O_RDONLY | os.O_DIRECTORY), CLIENT_FILE, "\n".join(lines) + "\n")
    except OSError:
        pass


def udp_session(conn, fam, addr, port):
    """Inner end of one UDP session: messages from conn go to the port, and
    what comes back goes to conn. Each message is one byte of framing
    (so an empty datagram isn't taken for the end) and the datagram."""
    try:
        u, target = upstream(fam, socket.SOCK_DGRAM, addr, port, connect=False)
    except OSError:
        conn.close()
        return
    u.settimeout(1)
    done = threading.Event()

    def back():
        while not done.is_set():
            try:
                d = u.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.send(b"\0" + d)
            except OSError:
                break
        done.set()

    t = threading.Thread(target=back, daemon=True)
    t.start()
    try:
        while not done.is_set():
            d = conn.recv(65537)
            if not d:
                break
            u.sendto(d[1:], (target, port))
    except OSError:
        pass
    done.set()
    t.join(2)
    u.close()
    conn.close()


def others_here(me_ns):
    """Is any other process in this network namespace?"""
    me = os.getpid()
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) == me:
            continue
        try:
            if os.readlink("/proc/%s/ns/net" % p) == me_ns:
                return True
        except OSError:
            continue
    return False


def inner(state):
    sockdir = os.path.join(state, "sock")
    os.chdir(sockdir)                       # relative names: socket paths max 108 bytes
    dfd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    write_file(dfd, "net.pid", "%d\n" % os.getpid())
    me_ns = os.readlink("/proc/self/ns/net")
    servers = {}                            # "tcp-PORT"/"udp-PORT" -> listening Unix socket
    sel = selectors.DefaultSelector()
    lonely_since = None
    start = time.time()
    kept = 0.0

    def tcp_session(conn, fam, addr, port):
        # The connect is here, not in the loop below: a service that listens
        # but doesn't accept would hold up every other port.
        try:
            up = upstream(fam, socket.SOCK_STREAM, addr, port)
        except OSError:
            conn.close()
            return
        splice(conn, up)

    def serve(usock, name, fam, addr, port):
        try:
            conn, _ = usock.accept()
        except OSError:                     # gone again, or out of descriptors: next time
            return
        target = udp_session if name.startswith("udp-") else tcp_session
        threading.Thread(target=target, args=(conn, fam, addr, port), daemon=True).start()

    try:
        while True:
            now = services()
            for name, (fam, addr, port) in now.items():
                if name in servers:
                    # the same port, now another socket's (a daemon that came
                    # back on another address): relay to where it is now
                    if sel.get_key(servers[name]).data != (name, fam, addr, port):
                        sel.modify(servers[name], selectors.EVENT_READ, (name, fam, addr, port))
                    continue
                kind = socket.SOCK_SEQPACKET if name.startswith("udp-") else socket.SOCK_STREAM
                # The firmware can write here: something of its own in the
                # way (a folder by that name) costs that port, not the relay.
                try:
                    try:
                        os.unlink(name)
                    except FileNotFoundError:
                        pass
                    u = socket.socket(socket.AF_UNIX, kind)
                except OSError:
                    continue
                try:
                    u.bind(name)
                    u.listen(16)
                except OSError:
                    u.close()
                    continue
                servers[name] = u
                sel.register(u, selectors.EVENT_READ, (name, fam, addr, port))
            for name in list(servers):
                if name not in now:
                    sel.unregister(servers[name])
                    servers.pop(name).close()
                    try:
                        os.unlink(name)
                    except OSError:
                        pass
            for key, _ in sel.select(timeout=POLL):
                serve(key.fileobj, *key.data)
            if time.time() - kept > 1:
                kept = time.time()
                try:
                    for what in keep_net("."):
                        print("[re-emu] put %s back (the firmware took it off)" % what, file=sys.stderr, flush=True)
                except (OSError, ValueError):   # lan.spec is the firmware's to garble: not the relay's end
                    pass
            # Leave once the firmware has: nothing else in this namespace
            # for a few seconds (after a grace period for the first start).
            if others_here(me_ns):
                lonely_since = None
            elif time.time() - start > 5:
                lonely_since = lonely_since or time.time()
                if time.time() - lonely_since > 3:
                    break
    finally:
        for name, u in servers.items():
            u.close()
            try:
                os.unlink(name)
            except OSError:
                pass
        if read_pid("net.pid") == os.getpid():
            os.unlink("net.pid")


# -- outer: on this machine -------------------------------------------------

def outer(state, shift, bind_addr):
    sockdir = os.path.join(state, "sock")
    os.chdir(sockdir)
    dfd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    write_file(dfd, "outer.pid", "%d\n" % os.getpid())
    try:
        low = int(open("/proc/sys/net/ipv4/ip_unprivileged_port_start").read())
    except (OSError, ValueError):
        low = 1024
    listeners = {}                          # "tcp-PORT"/"udp-PORT" -> (socket, host port)
    sessions = {}                           # (name, client address) -> [Unix socket, last used]
    sel = selectors.DefaultSelector()
    gone_since = None
    failed = {}                             # name -> when to try binding it again

    def say(msg):
        try:
            print("[re-emu] " + msg, file=sys.stderr, flush=True)
        except OSError:
            pass

    def label(name):                        # "80", or "53/udp"
        return name[4:] + ("/udp" if name.startswith("udp-") else "")

    def ports_file():
        text = "".join("%s %s:%d\n" % (label(n), bind_addr, hp)
                       for n, (s, hp) in sorted(listeners.items(), key=lambda i: (int(i[0][4:]), i[0]))
                       if s is not None)
        try:                                # whole or not at all: readers poll it
            write_file(dfd, "ports.tmp", text)
            os.replace("ports.tmp", "ports", src_dir_fd=dfd, dst_dir_fd=dfd)
        except OSError:
            pass

    def udp_back(up, s, client, sk):
        """Replies from the firmware, back to the address that sent. They
        keep the session too: a client that asks once and then only listens
        (a stream, a long poll) is not silent."""
        try:
            while True:
                d = up.recv(65537)
                if not d:
                    break
                s.sendto(d[1:], client)
                held = sessions.get(sk)
                if held is not None and held[0] is up:
                    held[1] = time.time()
        except OSError:
            pass

    def end_session(key):
        up, _ = sessions.pop(key)
        try:
            up.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        up.close()

    try:
        while True:
            names = {n for n in os.listdir(".") if relay_name(n)}
            for name in set(failed) - names:
                del failed[name]
            for name in sorted(names - set(listeners)):
                if failed.get(name, 0) > time.time():
                    continue
                port, udp = int(name[4:]), name.startswith("udp-")
                want = port + shift if port < low else port
                s = None
                for hp in range(want, min(want + 10, 65536)):
                    try:
                        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
                        if not udp:
                            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        s.bind((bind_addr, hp))
                        if not udp:
                            s.listen(16)
                        break
                    except OSError:
                        if s is not None:
                            s.close()
                        s = None
                if s is None:
                    if name not in failed:      # said once; tried again every few seconds
                        say("port %s: no free port from %d on %s (not relayed)" % (label(name), want, bind_addr))
                    failed[name] = time.time() + 5
                    continue
                failed.pop(name, None)
                listeners[name] = (s, hp)
                sel.register(s, selectors.EVENT_READ, name)
                note = "" if hp == want else " (%d was taken)" % want
                say("port %s -> %s:%d%s" % (label(name), bind_addr, hp, note))
                ports_file()
            for name in list(listeners):
                if name not in names:
                    s, hp = listeners.pop(name)
                    if s is not None:
                        sel.unregister(s)
                        s.close()
                    for key in [k for k in sessions if k[0] == name]:
                        end_session(key)
                    ports_file()
            for key, _ in sel.select(timeout=POLL):
                name = key.data
                if name.startswith("udp-"):
                    try:
                        d, client = key.fileobj.recvfrom(65536)
                    except OSError:
                        continue
                    sk = (name, client)
                    if sk not in sessions:
                        if not relay_name(name):
                            continue
                        try:
                            up = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                        except OSError:
                            continue
                        try:
                            up.settimeout(CONNECT_WAIT)
                            up.connect(name)
                            up.settimeout(None)
                        except OSError:
                            up.close()
                            continue
                        sessions[sk] = [up, 0]
                        threading.Thread(target=udp_back, args=(up, key.fileobj, client, sk), daemon=True).start()
                    sessions[sk][1] = time.time()
                    try:
                        sessions[sk][0].send(b"\0" + d)
                    except OSError:
                        end_session(sk)
                    continue
                try:
                    conn, _ = key.fileobj.accept()
                except OSError:             # reset before we got to it, or out of descriptors
                    continue
                try:
                    up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                except OSError:
                    conn.close()
                    continue
                try:
                    if not relay_name(name):
                        raise OSError("not the relay's socket")
                    up.settimeout(CONNECT_WAIT)
                    up.connect(name)
                    up.settimeout(None)
                except OSError:
                    conn.close()
                    up.close()
                    continue
                threading.Thread(target=splice, args=(conn, up), daemon=True).start()
            for sk in [k for k, v in sessions.items() if time.time() - v[1] > UDP_IDLE]:
                end_session(sk)
            inner_pid = read_pid("net.pid")
            if inner_pid and alive(inner_pid):
                gone_since = None
            else:
                # Not at once: the inner relay starts after this one, once
                # re-emu has set the run up (on a first run that takes a
                # while), and a run that follows another finds this one still
                # here. Its ports close as the inner relay's sockets go.
                # re-emu touches outer.wait when a new run means to use this
                # relay: the 20 seconds count from then.
                gone_since = gone_since or time.time()
                try:
                    asked = min(os.lstat("outer.wait").st_mtime, time.time())
                except OSError:
                    asked = 0
                if time.time() - max(gone_since, asked) > 20:
                    break
    finally:
        for sk in list(sessions):
            end_session(sk)
        for s, _ in listeners.values():
            if s is not None:
                s.close()
        try:
            os.unlink("ports")
        except FileNotFoundError:
            pass
        if read_pid("outer.pid") == os.getpid():
            os.unlink("outer.pid")


def lo_up():
    """Bring up loopback in a new network namespace (it starts down)."""
    import fcntl, struct
    SIOCGIFFLAGS, SIOCSIFFLAGS, IFF_UP = 0x8913, 0x8914, 0x1
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    flags = struct.unpack("16sH14x", fcntl.ioctl(s, SIOCGIFFLAGS, struct.pack("16sH14x", b"lo", 0)))[1]
    fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sH14x", b"lo", flags | IFF_UP))
    s.close()


def _ip(*args):
    import subprocess
    try:
        return subprocess.run(("ip",) + args, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except OSError:
        return False


LAN_FILE = "lan.spec"                       # in STATE/sock: what keep_net() keeps


def _addrs(name):
    """IPv4 addresses on interface NAME, from /proc/net/fib_trie's local
    routes, or None when it can't tell."""
    import fcntl, struct
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        flags = struct.unpack("16sH14x", fcntl.ioctl(s, 0x8913, struct.pack("16sH14x", name.encode(), 0)))[1]
    except OSError:
        return None                         # no such interface
    try:
        raw = fcntl.ioctl(s, 0x8915, struct.pack("16sH14x", name.encode(), 0))  # SIOCGIFADDR
        addr = socket.inet_ntoa(raw[20:24])
    except OSError:
        addr = None
    finally:
        s.close()
    return bool(flags & 1), addr


def keep_net(sockdir):
    """Put back loopback and the LAN address when the firmware took them away.
    OpenWrt's netifd reconfigures every interface when it starts; on the
    device it puts them back, but under emulation part of that fails and lo
    is left without 127.0.0.1, so nothing (the relay included) reaches
    services on it. Returns what it put back."""
    fixed = []
    st = _addrs("lo")
    if st and (not st[0] or st[1] is None):
        try:
            lo_up()
        except OSError:
            pass
        if st[1] is None:
            _ip("addr", "add", "127.0.0.1/8", "dev", "lo")
        fixed.append("lo 127.0.0.1")
    try:
        spec = open(os.path.join(sockdir, LAN_FILE)).read().strip()
    except OSError:
        spec = ""
    for item in filter(None, spec.split(",")):
        name, _, rest = item.partition("=")
        addr = rest.partition("@")[0]
        st = _addrs(name)
        if st is None:
            continue
        if not st[0]:
            _ip("link", "set", "dev", name, "up")
        if st[1] is None and "." in addr:
            _ip("addr", "add", addr, "broadcast", "+", "dev", name)
            fixed.append("%s %s" % (name, addr))
    return fixed


def lan_up(spec, sockdir=None):
    """Make the LAN interfaces of SPEC in this (new) namespace."""
    if sockdir:
        try:
            write_file(os.open(sockdir, os.O_RDONLY | os.O_DIRECTORY), LAN_FILE, spec + "\n")
        except OSError:
            pass
    for item in filter(None, spec.split(",")):
        name, _, rest = item.partition("=")
        addr, _, mac = rest.partition("@")
        kind = next((k for k in ("bridge", "dummy") if _ip("link", "add", name, "type", k)), None)
        if kind:
            if mac:
                _ip("link", "set", "dev", name, "address", mac)
            _ip("link", "set", "dev", name, "up")
            brd = ("broadcast", "+") if "." in addr else ()
            ok = _ip("addr", "add", addr, *brd, "dev", name)
            where = "%s (%s%s)" % (name, kind, ", " + mac if mac else "")
        else:
            # No bridge or dummy module (and a namespace can't load one):
            # the address alone, on loopback, still makes binds to it work.
            ok = _ip("addr", "add", addr, "dev", "lo", "label", "lo:" + name[:12])
            where = "loopback (no bridge or dummy kernel module for %s)" % name
        print("[re-emu] network: %s on %s%s" % (addr, where, "" if ok else ": FAILED (is iproute2's ip installed?)"),
              file=sys.stderr)


def _inside(root, path):
    """PATH inside ROOT, following links as the firmware would; /tmp and
    /var are re-emu's own (ROOT/.re-emu/tmp, var) when it made them."""
    cur = "/"
    parts = [p for p in path.split("/") if p]
    for _ in range(40):
        if not parts:
            break
        p = parts.pop(0)
        nxt = os.path.normpath(os.path.join(cur, p))
        host = root + nxt
        top = nxt.split("/")[1] if nxt != "/" else ""
        if top in ("tmp", "var") and os.path.isdir(os.path.join(root, ".re-emu", top)):
            host = os.path.join(root, ".re-emu") + nxt
        if os.path.islink(host):
            t = os.readlink(host)
            parts = [x for x in (t if t.startswith("/") else os.path.join(cur, t)).split("/") if x] + parts
            cur = "/"
            continue
        cur = nxt
    top = cur.split("/")[1] if cur != "/" else ""
    if top in ("tmp", "var") and os.path.isdir(os.path.join(root, ".re-emu", top)):
        return os.path.join(root, ".re-emu") + cur
    return root + cur


def _bits(mask):
    try:
        return sum(bin(int(x)).count("1") for x in mask.split("."))
    except ValueError:
        return 24


def _mac_ok(mac):
    parts = mac.split(":")
    try:
        return (len(parts) == 6 and all(len(p) == 2 and int(p, 16) >= 0 for p in parts)
                and not int(parts[0], 16) & 1 and mac != "00:00:00:00:00:00")
    except ValueError:
        return False


def lan_guess(root, nvram_ini=None):
    """(spec, where it came from), or (None, why not)."""
    import ipaddress
    net = _inside(root, "/etc/config/network")
    if os.path.isfile(net):
        block, opts = None, {}
        for line in open(net, errors="replace"):
            w = line.split(None, 2)
            if not w:
                continue
            if w[0] == "config":
                block = w[2].strip().strip("'\"") if len(w) > 2 and w[1] == "interface" else None
                continue
            if block == "lan" and w[0] == "option" and len(w) > 2:
                opts[w[1]] = w[2].strip().strip("'\"")
        if opts.get("ipaddr"):
            name = "br-lan" if opts.get("type") == "bridge" else (opts.get("ifname", "").split() or ["br-lan"])[0]
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", name):     # what --lan takes
                name = "br-lan"
            ip = opts["ipaddr"].split()[0]
            # newer OpenWrt: the prefix length in ipaddr itself (192.168.1.1/24)
            addr = ip if "/" in ip else "%s/%d" % (ip, _bits(opts.get("netmask", "255.255.255.0")))
            ipaddress.ip_interface(addr)
            mac = opts.get("macaddr", "")
            return "%s=%s%s" % (name, addr, "@" + mac if _mac_ok(mac) else ""), "/etc/config/network"
    nv = {}
    if nvram_ini and os.path.isfile(nvram_ini):
        for line in open(nvram_ini, errors="replace"):
            k, sep, v = line.rstrip("\n").partition("=")
            if sep and not k.startswith("#"):
                nv[k.strip()] = v.strip()
    if nv.get("lan_ipaddr"):
        name = (nv.get("lan_ifname", "").split() or ["br0"])[0]
        addr = "%s/%d" % (nv["lan_ipaddr"], _bits(nv.get("lan_netmask", "255.255.255.0")))
        ipaddress.ip_interface(addr)
        mac = next((nv[k] for k in ("lan_hwaddr", "et0macaddr", "lan_mac") if _mac_ok(nv.get(k, ""))), "")
        return "%s=%s%s" % (name, addr, "@" + mac if mac else ""), "NVRAM lan_ipaddr"
    return "br0=192.168.1.1/24", "nothing in the firmware says, so a common default"


if __name__ == "__main__":
    if sys.argv[1:2] == ["up"]:
        lo_up()
        if len(sys.argv) >= 3 and sys.argv[2] != "-":
            lan_up(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    elif len(sys.argv) >= 3 and sys.argv[1] == "lan-guess":
        try:
            spec, why = lan_guess(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
        except ValueError as e:
            sys.exit("re-emu: the firmware's LAN address doesn't parse: %s" % e)
        print(spec)
        print(why, file=sys.stderr)
    elif len(sys.argv) >= 4 and sys.argv[1] == "clients":
        clients_up(sys.argv[2], sys.argv[3])
    elif len(sys.argv) >= 3 and sys.argv[1] == "inner":
        inner(sys.argv[2])
    elif len(sys.argv) >= 5 and sys.argv[1] == "outer":
        outer(sys.argv[2], int(sys.argv[3]), sys.argv[4])
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
