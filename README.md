<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/re-emu-logo-dark.svg">
    <img alt="re-emu" src="assets/re-emu-logo.svg" width="300">
  </picture>
</h1>

Helpers for reverse-engineering embedded Linux firmware: running its programs
under QEMU, debugging them on the real device, and getting at the device
through its hardware.

| Command        | What it does                                                                                                                                                                                  |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `re-emu`       | Runs a program from an extracted firmware image under QEMU, contained in the image and kept off your network, with NVRAM settings worked out from the firmware itself. See [re-emu](#re-emu). |
| `gdbserver-up` | Puts a static gdbserver, built for the device's CPU, on a real device over SSH or its serial console, starts it, and prints the gdb command. See [gdbserver-up](#gdbserver-up).               |
| `uart-up`      | Opens a device's serial console: finds the speed from what the device sends, then runs picocom with the session logged. See [uart-up](#uart-up).                                              |
| `flash-dump`   | Reads a SPI flash chip with flashrom twice and keeps the dump only if both reads match. See [flash-dump](#flash-dump).                                                                        |

---

## Getting it

```bash
git clone https://github.com/BinaryWraith/re-emu.git
cd re-emu
```

```bash
./install.sh
```

The commands go in `~/.local/bin` and their support files in
`~/.re-tools/re-emu`. No root is needed. The installer is idempotent:
re-running it is the normal way to update.

| Command                       | Effect                                                |
| ----------------------------- | ----------------------------------------------------- |
| `./install.sh`                | Install all four helpers.                             |
| `./install.sh re-emu uart-up` | Install only the ones named.                          |
| `./install.sh --check`        | Show what's installed and which packages are missing. |
| `./install.sh --uninstall`    | Remove what it installed.                             |

`install.sh` installs no packages itself. `--check` lists the ones each
helper needs. On Ubuntu or Kali:

| Helper         | Packages                                                                                                                        |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `re-emu`       | `qemu-user` and `qemu-user-binfmt` (Kali: `qemu-user-static`), `clang`, `lld`, `python3`. Optional: `upx-ucl`, `gdb-multiarch`. |
| `gdbserver-up` | `python3`, `build-essential`, `xz-utils`                                                                                        |
| `uart-up`      | `python3`, `picocom`                                                                                                            |
| `flash-dump`   | `flashrom`                                                                                                                      |

[re-os](https://github.com/BinaryWraith/re-os)'s `re/install-re-tools.sh`
installs all of this, packages included, as part of its embedded RE toolkit.

---

## re-emu

Plain `qemu -L` has two traps with firmware that is meant to be attacked:

- **Programs it starts run from your system.** `-L` only redirects the
  program's own file opens. A shell it starts with `system()` is looked up on
  your machine, so your own `/bin/sh` runs the payload.
- **Its services listen on your network.** A backdoor on `0.0.0.0:5515` is
  open to everyone on your LAN.

`re-emu` closes both. It picks the right QEMU for the program's CPU, runs it
in a private namespace with the extracted filesystem as its `/`, and gives it
a network of its own. No sudo is needed.

It is not a security sandbox: firmware that sets out to escape can reach your
files with your permissions. Run an image you don't trust in a VM.

### Run a program

```bash
re-emu squashfs-root /usr/sbin/httpd
```

The first argument is the extracted root filesystem. The second is the
program, as a path inside it.

```bash
re-emu -C /www squashfs-root /usr/sbin/httpd
```

`-C` sets the working directory inside the firmware. Web servers that open
pages by relative path need their web root.

Daemons fork into the background and keep running, as on the device:

```bash
re-emu --ps squashfs-root
```

```bash
re-emu --stop squashfs-root
```

What you get without asking:

| Feature           | What happens                                                                                                                                                 |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Containment       | Every program the firmware starts comes from the firmware, not from your machine.                                                                            |
| Network           | The firmware gets its own network with the router's LAN interface. Its ports are relayed to `127.0.0.1` only (80 becomes 8080), and each mapping is printed. |
| NVRAM             | Router programs get the firmware's own factory defaults, read from its files and compiled-in tables. Your overrides go in `<rootfs>.nvram.ini`.              |
| `/tmp` and `/var` | Writable, kept between runs in `<rootfs>/.re-emu/`.                                                                                                          |
| Crash reports     | A crash prints the signal, the faulting address as module+offset, the registers and a backtrace.                                                             |
| Exec log          | Every program the firmware starts is logged with its arguments in `<rootfs>/.re-emu/exec.log`.                                                               |

`re-emu` keeps its state in `<rootfs>/.re-emu/` and creates no other file in
the rootfs.

Common options:

| Flag                         | Effect                                                                                |
| ---------------------------- | ------------------------------------------------------------------------------------- |
| `-C DIR`                     | Working directory inside the firmware (default `/`).                                  |
| `-E VAR=VALUE`               | Set an environment variable. Repeatable.                                              |
| `--env-file FILE`            | Environment from a file, one `VAR=VALUE` per line. Useful for driving a CGI.          |
| `-n FILE`                    | Your NVRAM values, overriding the firmware's defaults.                                |
| `-s`, `--strace`             | Print every system call.                                                              |
| `--expose`                   | Let its services listen on your network, on purpose.                                  |
| `--port-shift N`             | How far ports below 1024 move (default 8000).                                         |
| `--lan IFACE=ADDRESS/BITS`   | Set the router's LAN interface yourself. `--no-lan` leaves only loopback.             |
| `--client IP[@MAC]`          | A host on the router's LAN, which relayed requests come from. `--no-client` for none. |
| `--proc /proc/PATH=FILE`     | Give the firmware a `/proc` node your machine doesn't have.                           |
| `--flash FILE`               | Serve a flash chip to firmware that reads its own flash (Realtek-based TP-Link).      |
| `--fix-unaligned`            | 32-bit MIPS: finish misaligned loads and stores as the router's kernel would.         |
| `--fresh-tmp`, `--fresh-var` | Start this run with an empty `/tmp` or `/var`.                                        |
| `--host-net`                 | Share this machine's network instead.                                                 |
| `--no-contain`               | Use plain `qemu -L`.                                                                  |
| `--no-preload`               | Run the program bare, without re-emu's library.                                       |

If unpacking lost the files' execute permissions, QEMU refuses to run them.
This puts them back:

```bash
re-emu --fix-perms squashfs-root
```

`re-emu --help` lists every option, with more on how each one behaves.

### Debug it with gdb

```bash
re-emu -g 1234 squashfs-root /usr/sbin/httpd
```

The program waits for a debugger on `127.0.0.1:1234`, and `re-emu` prints the
`gdb-multiarch` command to run in a second terminal.

| Flag                            | Effect                                                                                                         |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `-g PORT`                       | Wait for a debugger on loopback.                                                                               |
| `--gdb-exec NAME`               | With `-g`: the first program called NAME that the firmware starts later waits for gdb. For a web server's CGI. |
| `--follow-fork[=child\|parent]` | With `-g`: the printed gdb command follows forks.                                                              |
| `--no-aslr`                     | The same addresses on every run.                                                                               |

QEMU's addresses are its own, not the device's.

### Boot the whole firmware

```bash
re-emu --boot squashfs-root
```

This runs the firmware's own start-up (OpenWrt-style `/etc/rc.d/S*` scripts,
else `rcS`, else what `/etc/inittab` runs) and leaves its daemons running.
Afterwards it lists them and the ports relayed. Output goes to
`<rootfs>/.re-emu/boot.log`.

| Flag                   | Effect                                                        |
| ---------------------- | ------------------------------------------------------------- |
| `--boot-skip NAME`     | Leave an init script out, for example `wireless`. Repeatable. |
| `--boot-timeout S`     | How long each init script may take (default 15 seconds).      |
| `--snapshot NAME`      | When the run ends, keep its `/tmp`, `/var` and `/etc/config`. |
| `--from-snapshot NAME` | Start a run from a fresh copy of that snapshot.               |
| `--no-conf`            | Ignore `<rootfs>.re-emu.conf`.                                |

Options every run on a rootfs needs can go in `<rootfs>.re-emu.conf`, next to
the rootfs, one per line.

### See what it runs, and test for command injection

```bash
re-emu --show-exec squashfs-root /usr/sbin/uhttpd -f -h /www -p 0.0.0.0:80
```

`--show-exec` prints every program the firmware starts, as it starts. For
firmware that is already running:

```bash
re-emu --watch squashfs-root
```

To test an input for command injection, type the word `reemuinj` into it
behind shell syntax: `;reemuinj`, `` `reemuinj` `` or `$(reemuinj)`. If a
shell the firmware starts has that word where a command goes, `re-emu` prints
`COMMAND INJECTION` with the command.

The check reads the command's text before the shell runs it, so it is a
prediction, not a trace. Also note, It misses commands that reach a shell another way (`eval`, a script
the firmware writes and then runs), and it doesn't see your data arriving as
an argument of a command the firmware meant to run.

| Flag or command              | Effect                                                               |
| ---------------------------- | -------------------------------------------------------------------- |
| `--show-exec`                | Print each program as it starts.                                     |
| `re-emu --watch <rootfs>`    | Follow the exec log of firmware already running.                     |
| `re-emu --exec-log <rootfs>` | Print the log readably, arguments shell-quoted.                      |
| `--loaded`                   | At the end, list every library and module the run's programs mapped. |
| `--no-inject`                | Turn the injection check off.                                        |

### Memory errors

```bash
re-emu --malloc-guard squashfs-root /usr/sbin/httpd
```

With `--malloc-guard`, every allocated block ends against a page the program
can't touch. A heap overflow then faults at the write that makes it, every
time, and the crash report says how many bytes past which allocation. A freed
block faults if it is used again.

| Flag                          | Effect                                                       |
| ----------------------------- | ------------------------------------------------------------ |
| `--malloc-guard`              | Catch overflows past the end of a block, and use after free. |
| `--malloc-guard=underflow`    | Put the guard page before each block instead.                |
| `--malloc-guard=history:N`    | How many recent allocations the report lists (default 32).   |
| `--malloc-guard=quarantine:N` | How many freed blocks stay untouchable (default 256).        |
| `--malloc-guard=align:8`      | Trade exactness for alignment, for code that needs it.       |
| `--no-crash-report`           | No crash report.                                             |

Settings combine with commas: `--malloc-guard=underflow,history:100`.

### Fuzzing with AFL++

Build [AFL++](https://github.com/AFLplusplus/AFLplusplus) and its QEMU once
per CPU:

```bash
re-emu --build-afl mips
```

Then fuzz a program, contained the same way. `@@` is the input file.

```bash
re-emu --fuzz -i seeds -o findings squashfs-root /bin/busybox gunzip -c @@
```

| Flag                            | Effect                                                                          |
| ------------------------------- | ------------------------------------------------------------------------------- |
| `--build-afl CPU...`            | Build AFL++ for those CPUs into `~/.re-tools/afl`.                              |
| `--fuzz -i SEEDS -o FINDINGS`   | Fuzz the program with AFL++ in QEMU mode.                                       |
| `--fuzz-net udp:PORT\|tcp:PORT` | For a daemon: each input reaches it as one datagram or connection on that port. |
| `--afl ARG`                     | Pass ARG to `afl-fuzz`. Repeatable: `--afl -t --afl 2000`.                      |

AFL also gets a dictionary of `reemuinj` tokens, and an input that makes the
firmware run one is saved as a crash.

---

## gdbserver-up

Puts a static gdbserver on a device you have a shell on, starts it, and
prints the gdb command to connect.

Start a program under gdbserver, over SSH:

```bash
gdbserver-up root@192.168.1.1 /usr/sbin/httpd
```

Or attach to one that is already running:

```bash
gdbserver-up root@192.168.1.1 --attach httpd
```

Over a serial console:

```bash
gdbserver-up serial:/dev/ttyUSB0 --attach httpd
```

Stop it again:

```bash
gdbserver-up root@192.168.1.1 --stop
```

It works out the device's CPU and builds a static gdbserver for it on first
use. That takes about a minute and a download of about 100 MB, checked
against pinned checksums, and is then cached in `~/.re-tools/gdbserver/`.

The device is one of:

| Device                | Reached by                                                       |
| --------------------- | ---------------------------------------------------------------- |
| `root@192.168.1.1`    | SSH. Also `ssh:root@192.168.1.1:2222`.                           |
| `serial:/dev/ttyUSB0` | A serial console at 115200 baud. Add `:57600` for another speed. |
| `tcp:192.168.1.1:23`  | A plain shell on a TCP port (a bind shell, not telnet).          |

| Flag                 | Effect                                                                    |
| -------------------- | ------------------------------------------------------------------------- |
| `--attach PID\|NAME` | Attach to a running process.                                              |
| `--stop`             | Stop gdbserver on the device.                                             |
| `-p`, `--port PORT`  | Port gdbserver listens on (default 2345).                                 |
| `--ip ADDRESS`       | The device's IP address, for the printed gdb command.                     |
| `--rootfs DIR`       | Your extracted firmware, so gdb has the program's and libraries' symbols. |
| `--cpu CPU`          | Skip CPU detection.                                                       |
| `--dir DIR`          | Where gdbserver goes on the device (default `/tmp`).                      |
| `--ssh 'OPTIONS'`    | Extra ssh options, such as `-i key`.                                      |
| `--list`             | The CPUs it can build for, and which are built.                           |
| `--build CPU`        | Build gdbserver for a CPU ahead of time.                                  |


---

## uart-up

Run it, then power the device on:

```bash
uart-up
```

It listens at each common speed, picks the one where the boot messages read
as text, and opens `picocom` at that speed. The whole session is logged to
`~/uart-logs/`. Leave with Ctrl-A, then Ctrl-X.

With a known adapter and speed, detection is skipped:

```bash
uart-up /dev/ttyUSB0 115200
```

| Flag             | Effect                                                                                         |
| ---------------- | ---------------------------------------------------------------------------------------------- |
| `--list`         | Show the serial adapters plugged in.                                                           |
| `--detect`       | Only find the speed, print it, and stop.                                                       |
| `--listen-only`  | Never type anything while detecting.                                                           |
| `--wait SECONDS` | How long to keep trying (default 30).                                                          |
| `--reset rts`    | Restart an ESP8266 or ESP32 board through the adapter. `--reset dtr` for Arduino-style boards. |
| `--log DIR`      | Where session logs go (default `~/uart-logs`).                                                 |

Note: A device that has already booted says nothing.

---

## flash-dump

See what chip is on the clip:

```bash
flash-dump --probe
```

Dump it:

```bash
flash-dump
```

It finds the programmer from what is plugged in (CH341A, CH347, FT2232H,
FT4232H, FT232H or Dediprog), reads the chip twice and keeps the dump only if
both reads are identical.  It also writes a
`.sha256` and a `.txt` with the chip, programmer and date.

It never erases or writes the chip.

| Flag            | Effect                                                     |
| --------------- | ---------------------------------------------------------- |
| `--probe`       | Only identify the chip.                                    |
| `-o FILE`       | Where to save the dump (default `dump-<chip>-<date>.bin`). |
| `-p PROGRAMMER` | The flashrom programmer, when it can't be worked out.      |
| `-c CHIP`       | The chip name, when flashrom finds several that match.     |
| `-n READS`      | How many reads to compare (default 2).                     |

---

## Tests

```bash
./run-tests
```

```bash
./run-tests --quick
```

The first runs everything and takes a few minutes. `--quick` leaves out the
tests that start real runs and takes seconds. No firmware and no installation
is involved. Tests whose tools are missing are skipped and say what they
needed.

To also run them on your own extracted firmware (on copies; the originals are
only read):

```bash
RE_EMU_TEST_FIRMWARE=/path/to/extracted/firmware ./run-tests
```

---

## Credits and licence

MIT: see [LICENSE](LICENSE).

`re-emu`'s NVRAM support takes ideas and data from
[FirmAE](https://github.com/pr0v3rbs/FirmAE) and the firmadyne `libnvram` it
builds on, both MIT. See [THIRD_PARTY.md](THIRD_PARTY.md).
