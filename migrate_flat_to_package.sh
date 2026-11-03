#!/bin/bash
#
# Host-side driver for migrate_flat_to_package.py.
#
# Deploys the migration script to one device, quiesces the running old install,
# triggers the migration and verifies the result against the mqtt broker.
#
#   ./migrate_flat_to_package.sh --ip <device-ip>
#   ./migrate_flat_to_package.sh --port /dev/ttyUSB0
#   ./migrate_flat_to_package.sh --ip <device-ip> --check-only
#   ./migrate_flat_to_package.sh --ip <device-ip> --config esp32config.hydrostatic6.local.json
#   ./migrate_flat_to_package.sh --ip <device-ip> --maintenance
#
# Serial is the safer transport: the raw repl transfers the input as a block, so
# the device's own log output cannot corrupt it. Over WebREPL a firing
# measure-callback logs into the same session and mangles pasted lines.

set -euo pipefail
ORIG_PWD="$PWD"
cd "$(dirname "$0")"

# local config file; on the device it always lands as /esp32config.local.json
CONFIG="esp32config.local.json"
SCRIPT="migrate_flat_to_package.py"
# Uploaded precompiled: importing the 20 KB source makes the device compile it,
# and that needs more contiguous heap than a running old install leaves on an
# esp32 without PSRAM (hydrostatic2 hung there without a single line of output).
# Bytecode-only .mpy (no native code) loads across all mpy v6.x firmwares -
# verified on 1.22 with the mipserver's 1.27 output.
SCRIPT_MPY="${SCRIPT%.py}.mpy"
MPY_CROSS=".venv/bin/mpy-cross"
# not .venv/bin/webreplcmd: its read loop waits forever when the prompt arrives
# split differently than it expects, and it has no timeout - see the script
WEBREPL_PY=".venv/bin/python"
WEBREPL_SESSION="scripts/webrepl_session.py"

# kills the periodic callbacks of the old install. Has to run in the *same*
# session as the command it precedes: a callback goes measure -> publish ->
# ensure_wifi_catch_reset(), which resets the device mid-migration.
#
# It has to bring its own watchdog feeder, too. Those callbacks are the only
# thing feeding the 30s WDT, an esp32 WDT cannot be stopped again, and this runs
# on the very first put - minutes before the migration script could arm a feeder
# of its own. Without this the device panics somewhere in between, and over
# WebREPL that looks like a hang: a panic-reset sends no FIN, so the host waits
# on a dead socket forever.
#
# No next(gen, default): MicroPython's next() takes no default and raises
# TypeError (hit on hydrostatic0, 1.22, where no WATCHDOG existed).
#
# WATCHDOG is looked up in the repl globals first - a flat install runs main.py
# as __main__, which micropython does not register in sys.modules (verified on
# device) - and only then in the loaded modules, where a package install has it.
QUIESCE='from machine import Timer; import sys; [Timer(i).deinit() for i in range(4)]; w=globals().get("WATCHDOG") or ([g for g in (getattr(m,"WATCHDOG",None) for m in sys.modules.values()) if g is not None]+[None])[0]; Timer(0).init(period=5000, mode=Timer.PERIODIC, callback=lambda t: w.feed()) if w is not None else print("no WATCHDOG found - assuming none is active")'

IP=""
PORT=""
MAC=""
ASSUME_YES=false
CHECK_ONLY=false
SKIP_CONFIG=false
MAINTENANCE=false
BOOT_MAINT="boot.maintenance.py"
MAIN_MAINT="main.maintenance.py"

die() { echo "ERROR: $*" >&2; exit 1; }
step() { echo; echo "=== $* ==="; }

usage() {
    sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'
    echo
    echo "Options:"
    echo "  --ip <addr>      migrate over WebREPL"
    echo "  --port <dev>     migrate over serial mpremote"
    echo "  --mac <hex>      MAC without colons; read from the device otherwise"
    echo "  --config <file>  local config to push and to read credentials from"
    echo "                   (default: esp32config.local.json; uploaded as"
    echo "                   /esp32config.local.json)"
    echo "  --check-only     pre-flight only, change nothing"
    echo "  --skip-config    do not push the config to the device"
    echo "  --maintenance    only put boot.maintenance.py/main.maintenance.py as /boot.py and"
    echo "                   /main.py (wifi + WebREPL, nothing else), then offer a"
    echo "                   hard reset. No migration, no config push."
    echo "  --yes            do not ask for confirmation"
    exit 0
}

while [ $# -gt 0 ]; do
    case "$1" in
        --ip) IP="$2"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        --mac) MAC="$2"; shift 2 ;;
        --config)
            [ $# -ge 2 ] || die "--config needs a file"
            # relative to where the caller stands, not to the script directory
            case "$2" in /*) CONFIG="$2" ;; *) CONFIG="$ORIG_PWD/$2" ;; esac
            shift 2 ;;
        --check-only) CHECK_ONLY=true; shift ;;
        --skip-config) SKIP_CONFIG=true; shift ;;
        --maintenance) MAINTENANCE=true; shift ;;
        --yes|-y) ASSUME_YES=true; shift ;;
        -h|--help) usage ;;
        *) die "unknown option: $1" ;;
    esac
done

[ -n "$IP" ] || [ -n "$PORT" ] || die "pass either --ip or --port (--help)"
[ -z "$IP" ] || [ -z "$PORT" ] || die "--ip and --port are mutually exclusive"

# ---------------------------------------------------------------- transport

# read only, without touching the timers: quiescing would also kill the msgtimer
# and thereby silence the mqtt connection of a healthy device. Nothing may be
# changed for identification and --check-only.
dev_cmd_ro() {  # <python-one-liner>
    if [ -n "$PORT" ]; then
        mpremote connect "$PORT" exec "$1"
    else
        "$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$WEBREPL_PW" cmd "$1"
    fi
}

dev_cmd() {  # <python-one-liner>, quiesces first
    if [ -n "$PORT" ]; then
        mpremote connect "$PORT" exec "$QUIESCE" >/dev/null 2>&1 || true
        mpremote connect "$PORT" exec "$1"
    else
        "$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$WEBREPL_PW" -B "$QUIESCE" cmd "$1"
    fi
}

dev_put() {  # <local> <remote>
    if [ -n "$PORT" ]; then
        mpremote connect "$PORT" exec "$QUIESCE" >/dev/null 2>&1 || true
        mpremote connect "$PORT" fs cp "$1" ":$2"
    else
        "$WEBREPL_PY" "$WEBREPL_SESSION" -i "$IP" -p "$WEBREPL_PW" -B "$QUIESCE" put "$1" "$2"
    fi
}

mqtt_running_since() {  # <seconds>
    local w="${1:-6}"
    timeout $((w + 3)) mosquitto_sub -h "$MQ_HOST" -p "$MQ_PORT" -u "$MQ_USER" -P "$MQ_PASS" \
        -t "esp32/${CLIENTID}/status" -C 1 -W "$w" 2>/dev/null \
        | python3 -c 'import sys,json; print(json.load(sys.stdin)["value"]["running_since"])' 2>/dev/null || true
}

# ---------------------------------------------------------------- pre-flight

step "Pre-flight"

for t in jq python3 mosquitto_sub mosquitto_pub; do
    command -v "$t" >/dev/null || die "$t not found"
done
[ -f "$CONFIG" ] || die "$CONFIG missing"
jq empty "$CONFIG" 2>/dev/null || die "$CONFIG is not valid JSON"
echo "  config:    $CONFIG"
[ -f "$SCRIPT" ] || die "$SCRIPT missing"
[ -x "$MPY_CROSS" ] || die "$MPY_CROSS not found (pip install mpy-cross into .venv)"
BUILD_DIR=$(mktemp -d)
trap 'rm -rf "$BUILD_DIR"' EXIT
"$MPY_CROSS" -o "$BUILD_DIR/$SCRIPT_MPY" "$SCRIPT" || die "mpy-cross failed for $SCRIPT"
# byte 2 is the arch/feature byte: 0 = plain bytecode, independent of the sub-version
[ "$(od -An -tx1 -N3 "$BUILD_DIR/$SCRIPT_MPY" | tr -d ' ')" = "4d0600" ] \
    || die "$SCRIPT_MPY is not a plain mpy v6 bytecode file"
echo "  $SCRIPT_MPY: $(wc -c <"$BUILD_DIR/$SCRIPT_MPY") bytes (from $(wc -c <"$SCRIPT"))"
if $MAINTENANCE; then
    [ -f "$BOOT_MAINT" ] || die "$BOOT_MAINT missing"
    [ -f "$MAIN_MAINT" ] || die "$MAIN_MAINT missing"
fi

if [ -n "$PORT" ]; then
    command -v mpremote >/dev/null || die "mpremote not found"
    [ -c "$PORT" ] || die "$PORT does not exist"
    if command -v fuser >/dev/null && fuser "$PORT" >/dev/null 2>&1; then
        die "$PORT is busy - close the open session"
    fi
else
    [ -x "$WEBREPL_PY" ] || die "$WEBREPL_PY not found"
    [ -f "$WEBREPL_SESSION" ] || die "$WEBREPL_SESSION missing"
    "$WEBREPL_PY" -c 'import webrepl' 2>/dev/null || die "python module 'webrepl' not installed in .venv"
    ping -c 2 -W 2 "$IP" >/dev/null 2>&1 || die "$IP does not answer to ping"
fi

MQ_HOST=$(jq -r '.mosquitto.MOSQUITTO_HOST' "$CONFIG")
MQ_PORT=$(jq -r '.mosquitto.MOSQUITTO_PORT' "$CONFIG")
MQ_USER=$(jq -r '.mosquitto.MOSQUITTO_USERNAME' "$CONFIG")
MQ_PASS=$(jq -r '.mosquitto.MOSQUITTO_PASSWORD' "$CONFIG")
WEBREPL_PW=$(jq -r '.webrepl.password' "$CONFIG")
if ! $MAINTENANCE; then
    MIP_INDEX=$(jq -r '.mip_index // empty' "$CONFIG")

    [ -n "$MIP_INDEX" ] || die "no 'mip_index' in $CONFIG - the device reads it from there"
    echo "  mip_index: $MIP_INDEX"

    # The mipserver pulls from GitHub via git fetch. It does not see local or
    # unpushed changes - the device would then silently get an older state.
    if git rev-parse --git-dir >/dev/null 2>&1; then
        if [ -n "$(git status --porcelain -- micropysensorbase/ 2>/dev/null)" ]; then
            echo "  WARNING: uncommitted changes under micropysensorbase/"
        fi
        git fetch -q origin 2>/dev/null || true
        ahead=$(git rev-list --count origin/main..HEAD 2>/dev/null || echo 0)
        [ "$ahead" = "0" ] || echo "  WARNING: $ahead commit(s) not pushed - mipserver serves the GitHub state"
    fi

    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$MIP_INDEX/package/py/micropysensorbase/latest.json" || echo 000)
    [ "$code" = "200" ] || die "mipserver answers with HTTP $code"
    echo "  mipserver: HTTP 200"
fi

step "Identify device"
if [ -z "$MAC" ]; then
    # Collect raw output first: with pipefail an empty grep would otherwise end
    # the script silently instead of showing the cause.
    raw=$(dev_cmd_ro 'import machine,ubinascii; print("MAC="+ubinascii.hexlify(machine.unique_id()).decode())' 2>&1 || true)
    MAC=$(printf '%s' "$raw" | grep -o 'MAC=[0-9a-f]*' | tail -1 | cut -d= -f2 || true)
    if [ -z "$MAC" ]; then
        echo "  device response:" >&2
        printf '%s\n' "$raw" | tail -3 | sed 's/^/    /' >&2
        if [ -z "$PORT" ]; then
            echo "  Note: WebREPL allows only ONE connection. An open or aborted" >&2
            echo "  session blocks the slot until the device restarts." >&2
        fi
        die "MAC could not be read - close the session or pass --mac"
    fi
fi
CLIENTID="esp32_${MAC}"
HOSTNAME=$(jq -r --arg m "$MAC" '.[$m].hostname // "?"' "$CONFIG")
echo "  MAC:      $MAC"
echo "  hostname: $HOSTNAME"
echo "  clientid: $CLIENTID"
if ! jq -e --arg m "$MAC" 'has($m)' "$CONFIG" >/dev/null; then
    echo "  WARNING: no per-MAC block for $MAC in $CONFIG - wrong --config?"
fi

BEFORE=$(mqtt_running_since 6)
echo "  running_since (before): ${BEFORE:-<none>}"

if $CHECK_ONLY; then
    step "check-only - nothing changed"
    exit 0
fi

# ---------------------------------------------------------------- maintenance mode

if $MAINTENANCE; then
    echo
    echo "Maintenance mode for $HOSTNAME ($CLIENTID) via ${IP:-$PORT}:"
    echo "  $BOOT_MAINT -> /boot.py, $MAIN_MAINT -> /main.py"
    echo "  everything else on the device stays as it is."
    if ! $ASSUME_YES; then
        read -r -p "Continue? [y/N] " answer
        case "$answer" in y|Y) ;; *) echo "aborted"; exit 1 ;; esac
    fi

    step "$BOOT_MAINT to the device as boot.py"
    dev_put "$BOOT_MAINT" "boot.py"
    step "$MAIN_MAINT to the device as main.py"
    dev_put "$MAIN_MAINT" "main.py"

    echo
    # A hard reset, not soft_reset(): an esp32 WDT survives a soft reset, and
    # the old install's (or the quiesce feeder's) watchdog is still running -
    # with nobody feeding it after the soft reset it would panic-reset the
    # device 30s later anyway, mid-boot. machine.reset() clears it.
    echo "A reset (machine.reset(), hard) restarts with the new boot.py/main.py:"
    echo "afterwards the device is idle, only wifi + WebREPL, and no watchdog is"
    echo "running any more. Without it the old install keeps its current state"
    echo "(timers quiesced, watchdog fed by the quiesce feeder) until the next reset."
    answer=n
    if $ASSUME_YES; then
        answer=y
    else
        read -r -p "machine.reset() now? [y/N] " answer
    fi
    case "$answer" in
        y|Y)
            step "reset"
            # webrepl_session.py recognises the reset and exits 0; the || true
            # covers the serial path, where mpremote reports the dropped port
            dev_cmd_ro 'import machine; machine.reset()' || true
            if [ -z "$PORT" ]; then
                # a full boot plus wifi association - one slot may take 30s
                echo "waiting for WebREPL to come back (max 90s)..."
                deadline=$((SECONDS + 90))
                ok=false
                while [ $SECONDS -lt $deadline ]; do
                    sleep 5
                    if out=$(dev_cmd_ro 'print("MAINT-CHECK", open("/boot.py").readline())' 2>&1) \
                        && printf '%s' "$out" | grep -q 'MAINT-CHECK.*maintenance'; then
                        ok=true
                        break
                    fi
                done
                if $ok; then
                    echo "OK: $HOSTNAME is back, running the maintenance boot.py."
                else
                    echo "WebREPL not back within 90s - check over serial, or wait for the"
                    echo "wifi retry loop in boot.py (it retries forever)."
                    exit 1
                fi
            fi
            ;;
        *) echo "no reset - do it later with: import machine; machine.reset()" ;;
    esac
    exit 0
fi

# ---------------------------------------------------------------- confirmation

if ! $ASSUME_YES; then
    echo
    echo "Migrating $HOSTNAME ($CLIENTID) via ${IP:-$PORT}."
    if $SKIP_CONFIG; then
        echo "Config on the device is left as is (--skip-config)."
    else
        echo "Pushes $CONFIG as /esp32config.local.json."
    fi
    echo "Deletes all files in / on the device and reinstalls via mip."
    read -r -p "Continue? [y/N] " answer
    case "$answer" in y|Y) ;; *) echo "aborted"; exit 1 ;; esac
fi

# ---------------------------------------------------------------- migration

if ! $SKIP_CONFIG; then
    step "$(basename "$CONFIG") to the device as esp32config.local.json"
    dev_put "$CONFIG" "esp32config.local.json"
fi

step "$SCRIPT_MPY to the device"
# a leftover .py from an earlier run would win over the .mpy on import
dev_cmd "import os
try:
    os.remove('$SCRIPT')
    print('removed stale $SCRIPT')
except OSError:
    pass"
dev_put "$BUILD_DIR/$SCRIPT_MPY" "$SCRIPT_MPY"

step "Trigger migration"
echo "On success the connection drops at the end (machine.reset) - that is expected."
echo
dev_cmd "import gc; gc.collect(); import ${SCRIPT%.py}" || echo "(connection closed - see verification)"

# ---------------------------------------------------------------- verification

step "Verification via the broker"
echo "waiting for a new boot (max 120s)..."
deadline=$((SECONDS + 120))
AFTER=""
while [ $SECONDS -lt $deadline ]; do
    AFTER=$(mqtt_running_since 10)
    if [ -n "$AFTER" ] && [ "$AFTER" != "$BEFORE" ]; then
        break
    fi
done

if [ -n "$AFTER" ] && [ "$AFTER" != "$BEFORE" ]; then
    echo
    echo "OK: $HOSTNAME has rebooted."
    echo "    before: ${BEFORE:-<none>}"
    echo "    after:  $AFTER"
    echo
    echo "Check the measurements (if nothing arrives, setup_pins hit an error):"
    echo "  mosquitto_sub -h $MQ_HOST -p $MQ_PORT -u $MQ_USER -P '<pw>' \\"
    echo "    -t 'esp32/${CLIENTID}/ma' -t 'esp32/${CLIENTID}/logging' -v -W 90"
else
    echo
    echo "NO new boot within 120s (running_since: ${AFTER:-<none>})."
    echo "The rescue boot.py is in flash from step 3 on, the device should be"
    echo "reachable over WiFi/WebREPL and report 'RESCUE-BOOT active' at boot."
    echo "$SCRIPT_MPY is still there and can be imported again."
    exit 1
fi
