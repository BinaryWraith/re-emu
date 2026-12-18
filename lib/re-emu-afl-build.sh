#!/usr/bin/env bash
# re-emu --build-afl CPU... : build AFL++ and its QEMU mode for re-emu --fuzz.
#
# Into $RE_ROOT/afl (~/.re-tools/afl):
#   src/                   AFL++, at a pinned release, with afl-fuzz & co.
#   afl-qemu-trace-<cpu>   AFL++'s QEMU for that CPU, linked statically: re-emu
#                          runs it inside the firmware's root filesystem, where
#                          this machine's libraries don't exist.
#   venv/                  Meson 0.61.5 (+ setuptools 84.2.1 for its distutils use;
#                          the pair checked together on Python 3.14):
#                          AFL++'s QEMU is QEMU 5.2, older than Meson 1.x.
#
# CPU names are re-emu's (and QEMU's): mips mipsel arm armeb aarch64 i386 x86_64
# ppc ... (any user-mode target of AFL++'s QEMU 5.2 that re-emu runs programs for).
set -euo pipefail

RE_ROOT="${RE_ROOT:-$HOME/.re-tools}"
A="$(realpath -m "$RE_ROOT/afl")"          # absolute: the build changes folder
TAG="v4.40c"
# The commit that tag names (read 2026-12-11): a tag can be moved, a commit
# can't. A new TAG needs its commit here: git ls-remote $REPO refs/tags/TAG
COMMIT="e5a8ba39ecf97d05e286fdd4e01da96554dbf64f"
REPO="https://github.com/AFLplusplus/AFLplusplus.git"

say() { printf '[re-emu] %s\n' "$*" >&2; }
die() { printf 're-emu: %s\n' "$*" >&2; exit 1; }

[[ $# -ge 1 ]] || die "--build-afl needs one or more CPUs (mips mipsel arm aarch64 i386 x86_64 ppc)"
for cpu in "$@"; do
    # the QEMU user-mode targets re-emu picks for a program (see its ELF table)
    case "$cpu" in mips|mipsel|mips64|mips64el|mipsn32|mipsn32el|arm|armeb|aarch64|aarch64_be|i386|x86_64|ppc|ppc64|ppc64le|riscv32|riscv64|sh4|sh4eb) ;;
        *) die "--build-afl: no AFL++ QEMU target for '$cpu'" ;;
    esac
done

missing=()
for t in git make cc c++ ninja pkg-config python3; do
    command -v "$t" >/dev/null 2>&1 || missing+=("$t")
done
for lib in libglib-2.0.a libpcre2-8.a libz.a; do
    found=0
    for f in /usr/lib/*/"$lib" /usr/lib/"$lib" /usr/lib64/"$lib"; do [[ -f "$f" ]] && found=1; done
    [[ $found -eq 1 ]] || missing+=("$lib")
done
if [[ ${#missing[@]} -gt 0 ]]; then
    die "missing ${missing[*]}: sudo apt install git build-essential ninja-build pkg-config python3-venv libglib2.0-dev libpcre2-dev zlib1g-dev libpixman-1-dev"
fi

mkdir -p "$A"
# One build at a time: every CPU's QEMU is built in the same source tree.
if command -v flock >/dev/null 2>&1; then
    exec 9>"$A/.lock"
    flock -n 9 || { say "another re-emu --build-afl is running: waiting for it"; flock 9; }
fi
if [[ ! -d "$A/src/.git" ]]; then
    [[ -e "$A/src" ]] && die "$A/src is there but isn't the AFL++ source (a fetch that was cut short?): remove it and run this again"
    say "fetching AFL++ $TAG"
    rm -rf "$A/src.fetch"
    git clone -q --depth 1 --branch "$TAG" "$REPO" "$A/src.fetch"
    got="$(git -C "$A/src.fetch" rev-parse HEAD)"
    if [[ "$got" != "$COMMIT" ]]; then
        rm -rf "$A/src.fetch"
        die "AFL++ $TAG is commit $got, not the $COMMIT this script knows: not building it"
    fi
    mv "$A/src.fetch" "$A/src"
fi
core=(afl-fuzz afl-showmap afl-tmin afl-analyze afl-gotcpu)
built=1
for t in "${core[@]}"; do [[ -x "$A/src/$t" ]] || built=0; done      # all of them: a build cut short leaves some
if [[ $built -eq 0 ]]; then
    say "building afl-fuzz and its tools (log: $A/build-core.log)"
    make -C "$A/src" -j"$(nproc)" "${core[@]}" \
        >"$A/build-core.log" 2>&1 || die "afl-fuzz didn't build: see $A/build-core.log"
fi
if [[ ! -x "$A/venv/bin/meson" ]]; then
    say "setting up Meson 0.61.5 for QEMU 5.2 (in $A/venv)"
    python3 -m venv "$A/venv"
    "$A/venv/bin/pip" install -q 'meson==0.61.5' 'setuptools==84.2.1'
fi
for cpu in "$@"; do
    if [[ -x "$A/afl-qemu-trace-$cpu" ]]; then
        say "afl-qemu-trace-$cpu: already built"
        continue
    fi
    say "building AFL++'s QEMU for $cpu, statically (several minutes; log: $A/build-qemu-$cpu.log)"
    ( cd "$A/src/qemu_mode" && PATH="$A/venv/bin:$PATH" CPU_TARGET="$cpu" STATIC=1 \
        ./build_qemu_support.sh ) >"$A/build-qemu-$cpu.log" 2>&1 \
        || die "AFL++'s QEMU for $cpu didn't build: see $A/build-qemu-$cpu.log"
    # whole or not at all: "already built" above goes by this file being there
    cp "$A/src/afl-qemu-trace" "$A/afl-qemu-trace-$cpu.tmp"
    mv -f "$A/afl-qemu-trace-$cpu.tmp" "$A/afl-qemu-trace-$cpu"
    say "built $A/afl-qemu-trace-$cpu"
done
