#!/usr/bin/env bash
# re-emu installer: puts the helpers in ~/.local/bin and their support files
# in ~/.re-tools/re-emu. No root needed; it installs no packages itself, but
# says which ones are missing.
#
#   ./install.sh                       all four helpers
#   ./install.sh re-emu uart-up        only these
#   ./install.sh --check               what's installed and what's missing
#   ./install.sh --uninstall           remove what this installed
#
# An identical copy is left alone, an older copy of ours is updated, and a
# file of the same name that isn't ours is never touched.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${RE_BIN:-$HOME/.local/bin}"
RE_ROOT="${RE_ROOT:-$HOME/.re-tools}"
LIB="$RE_ROOT/re-emu"
MARK="re-tools-wrapper"
ALL=(re-emu gdbserver-up uart-up flash-dump)

if [[ -t 1 ]]; then G=$'\e[32m'; Y=$'\e[33m'; D=$'\e[2m'; R=$'\e[0m'; else G=; Y=; D=; R=; fi
ok()   { printf '  %s+%s %s\n' "$G" "$R" "$*"; }
skip() { printf '  %s-%s %s\n' "$D" "$R" "$*"; }
warn() { printf '  %s!%s %s\n' "$Y" "$R" "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

# What each helper needs, as command:package.
deps() {
    case "$1" in
        re-emu)       echo "python3:python3 clang:clang ld.lld:lld unshare:util-linux nsenter:util-linux readelf:binutils qemu-arm:qemu-user" ;;
        gdbserver-up) echo "python3:python3 make:build-essential cc:build-essential xz:xz-utils tar:tar" ;;
        uart-up)      echo "python3:python3 picocom:picocom" ;;
        flash-dump)   echo "flashrom:flashrom" ;;
    esac
}

install_file() {
    local src="$1" dest="$2" mode="$3"
    if [[ -f "$dest" && ! -L "$dest" ]] && cmp -s "$src" "$dest"; then
        skip "up to date: ${dest/#$HOME/\~}"; return 0
    fi
    if [[ -e "$dest" || -L "$dest" ]]; then
        if [[ -L "$dest" ]] || ! { [[ "$dest" == *.c || "$dest" == *.py || "$dest" == */re-emu-afl-build.sh ]] || grep -q "$MARK" "$dest" 2>/dev/null; }; then
            warn "${dest/#$HOME/\~} exists and isn't ours - left alone"; return 0
        fi
        install -m "$mode" "$src" "$dest"; ok "updated: ${dest/#$HOME/\~}"; return 0
    fi
    mkdir -p "$(dirname "$dest")"
    install -m "$mode" "$src" "$dest"; ok "installed: ${dest/#$HOME/\~}"
}

check_deps() {
    local tool pkg missing=()
    for d in $(deps "$1"); do
        tool="${d%%:*}" pkg="${d#*:}"
        have "$tool" || missing+=("$pkg")
    done
    if [[ "$1" == re-emu ]]; then
        # Contained runs start the firmware's own programs through the
        # kernel's QEMU handler: Ubuntu packages it as qemu-user-binfmt,
        # Kali's qemu-user-static registers it.
        [[ -e /proc/sys/fs/binfmt_misc/qemu-arm ]] || missing+=("qemu-user-binfmt")
        have upx || skip "optional for re-emu: upx-ucl (unpacks UPX-packed programs)"
        have gdb-multiarch || skip "optional for re-emu: gdb-multiarch (for --fix-unaligned and -g)"
    fi
    if [[ ${#missing[@]} -gt 0 ]]; then
        mapfile -t missing < <(printf '%s\n' "${missing[@]}" | awk '!s[$0]++')
        warn "$1 needs: sudo apt install ${missing[*]}"
    fi
}

case "${1:-}" in
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --check)
        for h in "${ALL[@]}"; do
            if have "$h"; then ok "$h: $(command -v "$h")"; else warn "$h: not installed"; fi
            check_deps "$h"
        done
        case ":$PATH:" in *":$BIN:"*) ;; *) warn "$BIN isn't on your PATH" ;; esac
        exit 0 ;;
    --uninstall)
        for h in "${ALL[@]}"; do
            f="$BIN/$h"
            if [[ -f "$f" && ! -L "$f" ]] && grep -q "$MARK" "$f"; then rm -f "$f"; ok "removed ${f/#$HOME/\~}"; fi
        done
        rm -f "$LIB/re-emu-preload.c" "$LIB/re-emu-nvram.py" "$LIB/re-emu-unaligned.py" "$LIB/re-emu-net.py" "$LIB/re-emu-flash.py" "$LIB/re-emu-afl-build.sh" && ok "removed support files in ${LIB/#$HOME/\~}"
        skip "kept: ${RE_ROOT/#$HOME/\~}/gdbserver (built gdbservers) and ~/.cache/re-emu"
        exit 0 ;;
    -*) warn "unknown option $1 (./install.sh --help)"; exit 2 ;;
esac

want=("$@"); [[ ${#want[@]} -gt 0 ]] || want=("${ALL[@]}")
for h in "${want[@]}"; do
    [[ -f "$HERE/bin/$h" ]] || { warn "no helper called $h (they are: ${ALL[*]})"; exit 2; }
done
for h in "${want[@]}"; do
    install_file "$HERE/bin/$h" "$BIN/$h" 755
    if [[ "$h" == re-emu ]]; then
        install_file "$HERE/lib/re-emu-preload.c" "$LIB/re-emu-preload.c" 644
        install_file "$HERE/lib/re-emu-nvram.py"  "$LIB/re-emu-nvram.py"  644
        install_file "$HERE/lib/re-emu-unaligned.py" "$LIB/re-emu-unaligned.py" 644
        install_file "$HERE/lib/re-emu-net.py" "$LIB/re-emu-net.py" 644
        install_file "$HERE/lib/re-emu-flash.py" "$LIB/re-emu-flash.py" 644
        install_file "$HERE/lib/re-emu-afl-build.sh" "$LIB/re-emu-afl-build.sh" 644
        rm -f "$LIB/nvramfake.c"                  # its old name
    fi
    check_deps "$h"
done
case ":$PATH:" in
    *":$BIN:"*) ;;
    *) warn "$BIN isn't on your PATH: add it to your shell's startup file" ;;
esac
