#!/bin/bash
# Compile single files with mpy-cross and copy them to a running device over WebREPL.
# The WebREPL counterpart to deploy_locally.sh (which needs USB/mpremote).
#
#   ./deploy_webrepl.sh --ip 192.168.1.42 micropysensorbase/measurements.py
#   ./deploy_webrepl.sh --ip 192.168.1.42 --all
#
# Mapping:
#   micropysensorbase/X.py    -> mpy-cross -> /lib/micropysensorbase/X.mpy
#                                (a stale /lib/micropysensorbase/X.py is removed,
#                                 it would shadow the .mpy on import)
#   micropysensorbase/X.mpy   -> /lib/micropysensorbase/X.mpy
#   micropysensorbase/X.json  -> /lib/micropysensorbase/X.json
#   boot.py, main.py, ...     -> /<name>  (root files, copied as source)
#   esp32config*.local.json   -> /esp32config.local.json
#
# Before each transfer the device is quiesced (all timers stopped, watchdog fed
# by a timer), so it cannot reset in the middle of an upload. It therefore stops
# measuring until the reset at the end (skip with --no-reset).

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
EOF
    exit 1
}

IP=""; PW=""; CONFIG=""; ALL=false; RESET=true; FORCE=false
FILES=()
while [ $# -gt 0 ]; do
    case "$1" in
        --ip) IP="${2:-}"; shift 2 ;;
        --password) PW="${2:-}"; shift 2 ;;
        --config) CONFIG="${2:-}"; shift 2 ;;
        --all) ALL=true; shift ;;
        --no-reset) RESET=false; shift ;;
        --force) FORCE=true; shift ;;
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
if [ -x .venv/bin/mpy-cross ]; then MPY_CROSS=.venv/bin/mpy-cross; else MPY_CROSS=$(command -v mpy-cross) || die "mpy-cross not found"; fi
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

# ---------------------------------------------------------------- build the transfer list

LOCAL=(); REMOTE=(); SHADOWED=()
for f in "${FILES[@]}"; do
    f="${f#./}"
    case "$f" in
        "$PKG"/*.py)
            [ -f "$f" ] || die "$f not found"
            mpy="${f%.py}.mpy"
            if $FORCE || [ ! -f "$mpy" ] || [ "$f" -nt "$mpy" ]; then
                echo "mpy-cross $f"
                "$MPY_CROSS" "$f" || die "mpy-cross failed for $f"
            fi
            LOCAL+=("$mpy"); REMOTE+=("$DEV_PKG/$(basename "$mpy")")
            SHADOWED+=("$DEV_PKG/$(basename "$f")")
            ;;
        "$PKG"/*.mpy|"$PKG"/*.json)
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

session() { "$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$PW" -B "$QUIESCE" "$@"; }

# create the package dir and remove .py files that would shadow the new .mpy
py_list=$(printf '"%s",' "${SHADOWED[@]+"${SHADOWED[@]}"}")
PREP="import os
for d in ('/lib', '$DEV_PKG'):
    try: os.mkdir(d)
    except OSError: pass
for p in ($py_list):
    try: os.remove(p); print('removed', p)
    except OSError: pass
"
echo "== prepare $IP"
session cmd "$PREP" || die "prepare failed (WebREPL allows only ONE connection - is another session open?)"

for i in "${!LOCAL[@]}"; do
    echo "== ${LOCAL[$i]} -> ${REMOTE[$i]}"
    session put "${LOCAL[$i]}" "${REMOTE[$i]}" || die "put ${LOCAL[$i]} failed"
done

if $RESET; then
    echo "== reset"
    "$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$PW" cmd "import machine; machine.reset()" || true
else
    echo "NOTE: device is quiesced (no measurements) until the next reset."
fi
echo "done: ${#LOCAL[@]} file(s)"
