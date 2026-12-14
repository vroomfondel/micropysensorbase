#!/bin/bash
# Compile single files with mpy-cross and copy them to a running device over WebREPL.
# The WebREPL counterpart to deploy_locally.sh (which needs USB/mpremote).
#
#   ./deploy_webrepl.sh --ip 192.168.1.42 micropysensorbase/measurements.py
#   ./deploy_webrepl.sh --ip 192.168.1.42 --all
#
# Mapping:
#   micropysensorbase/X.py    -> mpy-cross -> .build/mpy-vM.S/X.mpy -> /lib/micropysensorbase/X.mpy
#                                (a stale /lib/micropysensorbase/X.py is removed,
#                                 it would shadow the .mpy on import)
#   micropysensorbase/X.mpy   -> /lib/micropysensorbase/X.mpy (header checked)
#   micropysensorbase/X.json  -> /lib/micropysensorbase/X.json
#   boot.py, main.py, ...     -> /<name>  (root files, copied as source)
#   esp32config*.local.json   -> /esp32config.local.json
#
# Files are uploaded as <name>.tmp and renamed into place only after all arrived.
# The node keeps running during the transfer (file transfer is handled in C by the
# WebREPL, the REPL is only needed for the short mkdir/rename/reset commands). No Ctrl-C
# is ever sent blindly (see scripts/webrepl_session.py ensure_prompt). --quiesce brings
# back the old behaviour of stopping all timers first.
#
# mpy version check: the device is asked for the .mpy version it loads
# (sys.implementation._mpy) before anything is compiled. An mpy-cross that emits
# exactly that version is picked from --mpy-cross, .venv/bin/mpy-cross,
# .mpy-cross-*/mpy_cross/mpy-cross and $PATH. Every .mpy is checked against the
# device before the first transfer. Install another one with e.g.
#   .venv/bin/pip install --target .mpy-cross-1.22 mpy-cross==1.22.2

set -euo pipefail
cd "$(dirname "$0")"

WEBREPL_PY=".venv/bin/python"
WEBREPL_SESSION="scripts/webrepl_session.py"
PKG="micropysensorbase"
DEV_PKG="/lib/micropysensorbase"

# same as in migrate_flat_to_package.sh
QUIESCE='from machine import Timer; import sys; [Timer(i).deinit() for i in range(4)]; w=globals().get("WATCHDOG") or ([g for g in (getattr(m,"WATCHDOG",None) for m in sys.modules.values()) if g is not None]+[None])[0]; Timer(0).init(period=5000, mode=Timer.PERIODIC, callback=lambda t: w.feed()) if w is not None else print("no WATCHDOG found - assuming none is active")'

die() { echo "ERROR: $*" >&2; exit 1; }

usage() {
    cat <<EOF
usage: $0 --ip <addr> [options] <file>... | --all

  --ip <addr>        device address (WebREPL, port 8266)
  --password <pw>    WebREPL password (default: .webrepl.password from --config)
  --config <file>    config to read the password from (default: the esp32config*.local.json
                     given as file, else esp32config.local.json)
  --all              every file listed in package.json
  --no-reset         do not reset the device afterwards
  --force            mpy-cross even if the .mpy is newer than the .py
  --mpy-cross <bin>  use this mpy-cross (still checked against the device)
  --dry-run          query the device and compile, but transfer nothing
  --quiesce          stop the node's timers before the transfer (old behaviour). Not the
                     default any more: if the session dies afterwards nothing feeds the
                     watchdog reliably, and the transfer itself does not need it
  --mpy-version M.S  do not ask the device for its mpy version (saves a session, e.g.
                     for a device that is only reachable for a few seconds)
EOF
    exit 1
}

IP=""; PW=""; CONFIG=""; ALL=false; RESET=true; FORCE=false; MPY_CROSS=""; DRY=false; FORCE_MPY=""; DO_QUIESCE=false; PAUSE="${DEPLOY_PAUSE_S:-6}"
FILES=()
while [ $# -gt 0 ]; do
    case "$1" in
        --ip) IP="${2:-}"; shift 2 ;;
        --password) PW="${2:-}"; shift 2 ;;
        --config) CONFIG="${2:-}"; shift 2 ;;
        --all) ALL=true; shift ;;
        --no-reset) RESET=false; shift ;;
        --force) FORCE=true; shift ;;
        --dry-run) DRY=true; shift ;;
        --quiesce) DO_QUIESCE=true; shift ;;
        --mpy-version) FORCE_MPY="${2:-}"; shift 2 ;;
        --mpy-cross) MPY_CROSS="${2:-}"; shift 2 ;;
        -h|--help) usage ;;
        -*) die "unknown option: $1" ;;
        *) FILES+=("$1"); shift ;;
    esac
done

[ -n "$IP" ] || usage
if $ALL; then
    mapfile -t -O "${#FILES[@]}" FILES < <(jq -r '.urls[][0]' package.json)
fi
[ ${#FILES[@]} -gt 0 ] || usage

[ -x "$WEBREPL_PY" ] || die "$WEBREPL_PY not found"
"$WEBREPL_PY" -c 'import webrepl' 2>/dev/null || die "python module 'webrepl' not installed in .venv"
if [ -z "$CONFIG" ]; then
    # a deployed local config is also the one to read the password from
    CONFIG="esp32config.local.json"
    for f in "${FILES[@]}"; do
        case "${f#./}" in esp32config*.local.json) CONFIG="${f#./}" ;; esac
    done
fi
if [ -z "$PW" ]; then
    [ -f "$CONFIG" ] || die "$CONFIG not found - pass --password or --config"
    PW=$(jq -r '.webrepl.password // empty' "$CONFIG")
    [ -n "$PW" ] || die "no .webrepl.password in $CONFIG"
fi

# ---------------------------------------------------------------- mpy version of the device

NEED_MPY=false
for f in "${FILES[@]}"; do case "${f#./}" in "$PKG"/*.py|"$PKG"/*.mpy) NEED_MPY=true ;; esac; done
DEV_MPY="$FORCE_MPY"
if $NEED_MPY && [ -z "$DEV_MPY" ]; then
    echo "== query mpy version of $IP"
    # the marker is split so that the echoed command itself does not match
    raw=$("$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$PW" -t 15 -T 20 cmd \
        'import sys; m=sys.implementation._mpy; print("MPY"+"VER=%d.%d" % (m & 0xff, (m >> 8) & 3), sys.version)' 2>&1 | tr -d '\r' || true)
    DEV_MPY=$(printf '%s' "$raw" | grep -o 'MPYVER=[0-9]*\.[0-9]*' | tail -1 | cut -d= -f2 || true)
    if [ -z "$DEV_MPY" ]; then
        printf '%s\n' "$raw" | tail -3 | sed 's/^/    /' >&2
        die "could not read the mpy version (WebREPL allows only ONE connection - is another session open?)"
    fi
    echo "  device loads mpy v$DEV_MPY ($(printf '%s' "$raw" | grep -o 'MicroPython v[^;]*' | tail -1 || true))"
fi

emits() { "$1" --version 2>/dev/null | grep -o 'mpy v[0-9]*\.[0-9]*' | cut -dv -f2; }

NEED_CROSS=false
for f in "${FILES[@]}"; do case "${f#./}" in "$PKG"/*.py) NEED_CROSS=true ;; esac; done
if $NEED_CROSS; then
    if [ -n "$MPY_CROSS" ]; then
        candidates=("$MPY_CROSS")
    else
        candidates=(.venv/bin/mpy-cross .mpy-cross-*/mpy_cross/mpy-cross)
        p=$(command -v mpy-cross || true); [ -z "$p" ] || candidates+=("$p")
    fi
    MPY_CROSS=""
    for c in "${candidates[@]}"; do
        [ -x "$c" ] || continue
        v=$(emits "$c" || true)
        echo "  $c emits mpy v${v:-?}"
        if [ "$v" = "$DEV_MPY" ]; then MPY_CROSS="$c"; break; fi
    done
    [ -n "$MPY_CROSS" ] || die "no mpy-cross emits mpy v$DEV_MPY - install the matching one, e.g.
    .venv/bin/pip install --target .mpy-cross-X.Y mpy-cross==<firmware version>"
    echo "  using $MPY_CROSS"
fi
BUILD=".build/mpy-v${DEV_MPY:-none}"

# <file.mpy>: ok if the major version matches and the sub-version is not newer
check_mpy() {
    local h
    read -r -a h < <(od -An -tu1 -N3 "$1")
    [ "${h[0]:-}" = 77 ] || die "$1 is not an .mpy file"
    local v="${h[1]}.$(( h[2] & 3 ))"
    [ "${h[1]}" = "${DEV_MPY%.*}" ] && [ $(( h[2] & 3 )) -le "${DEV_MPY#*.}" ] \
        || die "$1 is mpy v$v, device loads v$DEV_MPY"
}

# ---------------------------------------------------------------- build the transfer list

LOCAL=(); REMOTE=(); SHADOWED=()
for f in "${FILES[@]}"; do
    f="${f#./}"
    case "$f" in
        "$PKG"/*.py)
            [ -f "$f" ] || die "$f not found"
            mpy="$BUILD/$(basename "${f%.py}").mpy"
            if $FORCE || [ ! -f "$mpy" ] || [ "$f" -nt "$mpy" ]; then
                echo "mpy-cross $f"
                mkdir -p "$BUILD"
                "$MPY_CROSS" -o "$mpy" "$f" || die "mpy-cross failed for $f"
            fi
            check_mpy "$mpy"
            LOCAL+=("$mpy"); REMOTE+=("$DEV_PKG/$(basename "$mpy")")
            SHADOWED+=("$DEV_PKG/$(basename "$f")")
            ;;
        "$PKG"/*.mpy)
            [ -f "$f" ] || die "$f not found"
            check_mpy "$f"
            LOCAL+=("$f"); REMOTE+=("$DEV_PKG/$(basename "$f")")
            ;;
        "$PKG"/*.json)
            [ -f "$f" ] || die "$f not found"
            LOCAL+=("$f"); REMOTE+=("$DEV_PKG/$(basename "$f")")
            ;;
        esp32config*.local.json)
            [ -f "$f" ] || die "$f not found"
            LOCAL+=("$f"); REMOTE+=("/esp32config.local.json")
            ;;
        */*)
            die "don't know where $f belongs on the device"
            ;;
        *)
            [ -f "$f" ] || die "$f not found"
            LOCAL+=("$f"); REMOTE+=("/$f")
            ;;
    esac
done

# ---------------------------------------------------------------- transfer

if $DRY; then
    for i in "${!LOCAL[@]}"; do echo "  would put ${LOCAL[$i]} -> ${REMOTE[$i]}"; done
    echo "dry run: nothing transferred"
    exit 0
fi

# one connection at a time, and a pause after each: the node only notices the closed
# connection when its main thread polls the sockets again; reconnecting at once can hit
# the single WebREPL slot while the old connection still occupies it
session() { local rc=0; "$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$PW" "$@" || rc=$?; sleep "$PAUSE"; return $rc; }

# create the package dir
PREP="import os
for d in ('/lib', '$DEV_PKG'):
    try: os.mkdir(d)
    except OSError: pass
"
echo "== prepare $IP"
if $DO_QUIESCE; then
    # the timers stay stopped until the reset, later sessions need not repeat it
    session -B "$QUIESCE" cmd "$PREP" || die "prepare failed (WebREPL allows only ONE connection - is another session open?)"
else
    session cmd "$PREP" || die "prepare failed (REPL busy, or another WebREPL session open?)"
fi

# Every file goes to <name>.tmp first. A reset or a dropped connection in the middle of a
# transfer then leaves a broken .tmp, never a broken module (a half wifi.mpy = no WiFi =
# only USB helps). Only when all files are there are they renamed, in one short command.
for i in "${!LOCAL[@]}"; do
    echo "== ${LOCAL[$i]} -> ${REMOTE[$i]}.tmp"
    session put "${LOCAL[$i]}" "${REMOTE[$i]}.tmp" || die "put ${LOCAL[$i]} failed - the device still has the old files (plus .tmp leftovers)"
done

# rename all .tmp into place (FAT refuses to rename onto an existing file: remove first),
# then remove .py files that would shadow the new .mpy
dst_list=$(printf '"%s",' "${REMOTE[@]}")
py_list=$(printf '"%s",' "${SHADOWED[@]+"${SHADOWED[@]}"}")
COMMIT="import os
for p in ($dst_list):
    try: os.rename(p+'.tmp', p)
    except OSError: os.remove(p); os.rename(p+'.tmp', p)
for p in ($py_list):
    try: os.remove(p); print('removed', p)
    except OSError: pass
print('COMMIT'+'TED', len(($dst_list)))
"
echo "== rename .tmp into place"
out=$(session cmd "$COMMIT" 2>&1) || { printf '%s\n' "$out"; die "rename failed - check the device for .tmp files"; }
printf '%s\n' "$out" | grep -q "COMMITTED" || { printf '%s\n' "$out"; die "rename not confirmed - check the device for .tmp files"; }
echo "  ok"

if $RESET; then
    echo "== reset"
    "$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$PW" cmd "import machine; machine.reset()" || true
else
    $DO_QUIESCE && echo "NOTE: device is quiesced (no measurements) until the next reset."
    echo "NOTE: the new files are loaded at the next reset."
fi
echo "done: ${#LOCAL[@]} file(s)"
