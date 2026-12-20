#!/bin/bash
# Boot control of a node via retained MQTT instruction (read at boot by the device).
#
#   scripts/bootcontrol.sh mynode show
#   scripts/bootcontrol.sh mynode safe --once          # next boot only, node deletes it itself
#   scripts/bootcontrol.sh mynode nomeasure            # persistent until cleared
#   scripts/bootcontrol.sh mynode update -y            # always one-shot
#   scripts/bootcontrol.sh mynode normal               # clear (empty retained payload); same: clear
#   scripts/bootcontrol.sh mynode send reboot          # non-retained, to the running node (control topic)
#   scripts/bootcontrol.sh mynode send switchap wifi2  # with argument (slot, "SSID with spaces", bssid)
#   scripts/bootcontrol.sh mynode send rescanwifi best
#   scripts/bootcontrol.sh mynode safe --dry-run       # print topic/payload only
#
# Commands: show | normal | clear | nomeasure | safe | update | send <word> [<arg>]
# Options:  --once  --config <file>  --dry-run  -y  -h|--help
# Default config: esp32config.<hostname>.local.json, else esp32config.local.json
# Topics (clientid = esp32_<mac>) come from .mosquitto.{bootcontrol,control,status,lwt}feed if present,
# else esp32/<clientid>/{bootcontrol,control,status,LWT}; state = <bootcontrol topic>/state, lastreset
# = esp32/<clientid>/lastreset.

set -euo pipefail
cd "$(dirname "$0")/.."

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; }

NAME=""; CMD=""; WORD=""; ARG=""; CONFIG=""; ONCE=false; DRY=false; YES=false
POS=()
while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --once) ONCE=true ;;
        --dry-run) DRY=true ;;
        -y) YES=true ;;
        --config) [ $# -ge 2 ] || die "--config needs a file"; CONFIG="$2"; shift ;;
        -*) die "unknown option $1 (see --help)" ;;
        *) POS+=("$1") ;;
    esac
    shift
done
[ ${#POS[@]} -ge 2 ] || { usage >&2; die "need <hostname> <command>"; }
NAME="${POS[0]}"; CMD="${POS[1]}"
case "$CMD" in
    show|normal|clear|nomeasure|safe|update) [ ${#POS[@]} -eq 2 ] || die "unexpected argument ${POS[2]}" ;;
    send) [ ${#POS[@]} -eq 3 ] || [ ${#POS[@]} -eq 4 ] || die "usage: send <word> [<arg>]"
          WORD="${POS[2]}"; [ ${#POS[@]} -lt 4 ] || ARG="${POS[3]}" ;;
    *) die "unknown command \"$CMD\" (show|normal|clear|nomeasure|safe|update|send)" ;;
esac
[[ "$NAME" =~ ^[A-Za-z0-9_.-]+$ ]] || die "invalid hostname \"$NAME\""
if [ "$CMD" = send ]; then [[ "$WORD" =~ ^[A-Za-z0-9_-]+$ ]] || die "invalid word \"$WORD\""
    # the device splits at the first whitespace: the rest is the argument (may contain spaces, e.g. an SSID)
    if [ ${#POS[@]} -eq 4 ]; then
        [ -n "$ARG" ] || die "empty argument"
        if [[ "$ARG" =~ [[:cntrl:]] ]]; then die "invalid argument (control character)"; fi
    fi
fi

for c in jq mosquitto_sub mosquitto_pub; do command -v "$c" >/dev/null || die "$c not installed"; done

if [ -z "$CONFIG" ]; then
    if [ -f "esp32config.$NAME.local.json" ]; then CONFIG="esp32config.$NAME.local.json"
    else CONFIG="esp32config.local.json"; fi
fi
[ -f "$CONFIG" ] || die "config $CONFIG not found"
jq -e . "$CONFIG" >/dev/null 2>&1 || die "$CONFIG is not valid JSON"

MAC=$(jq -r --arg n "$NAME" 'to_entries[] | select((.value|type)=="object" and .value.hostname==$n) | .key' "$CONFIG" | head -1)
[ -n "$MAC" ] || die "no section with hostname \"$NAME\" in $CONFIG"
CLIENTID="esp32_$MAC"

topic() { # <feed key> <default template>
    local t; t=$(jq -r --arg k "$1" '.mosquitto[$k] // empty' "$CONFIG")
    [ -n "$t" ] || t="$2"
    echo "${t//\{clientid\}/$CLIENTID}"
}
T_BOOT=$(topic bootcontrolfeed 'esp32/{clientid}/bootcontrol')
T_STATE="$T_BOOT/state"
T_CTRL=$(topic controlfeed 'esp32/{clientid}/control')
T_STATUS=$(topic statusfeed 'esp32/{clientid}/status')
T_LWT=$(topic lwtfeed 'esp32/{clientid}/LWT')
T_RESET=$(topic lastresetfeed 'esp32/{clientid}/lastreset')

H=$(jq -r '.mosquitto.MOSQUITTO_HOST // empty' "$CONFIG"); PORT=$(jq -r '.mosquitto.MOSQUITTO_PORT // 1883' "$CONFIG")
U=$(jq -r '.mosquitto.MOSQUITTO_USERNAME // empty' "$CONFIG"); P=$(jq -r '.mosquitto.MOSQUITTO_PASSWORD // empty' "$CONFIG")
[ -n "$H" ] || die "no .mosquitto.MOSQUITTO_HOST in $CONFIG"
AUTH=(); [ -z "$U" ] || AUTH=(-u "$U" -P "$P")
CONN=(-h "$H" -p "$PORT" "${AUTH[@]}")

# retained value of a topic, empty string if none (never hangs: -W)
get() { mosquitto_sub "${CONN[@]}" -t "$1" -C 1 -W 3 2>/dev/null || true; }
jqs() { jq -r "$1" 2>/dev/null <<<"$2" || true; }

show() {
    local v
    echo "== $NAME ($CLIENTID) on $H =="
    v=$(get "$T_LWT"); echo "LWT:         ${v:-(none)}"
    v=$(get "$T_STATUS")
    if [ -n "$v" ] && jq -e . >/dev/null 2>&1 <<<"$v"; then
        echo "status:      $(jqs '"ip=\(.value.wifi.ip // "?") rssi=\(.value.wifi.strength // "?") ssid=\(.value.wifi.config.ssid // "?") up=\(.value.runtime_seconds // "?")s since=\(.value.running_since // "?") at=\(.created_at // "?")"' "$v")"
    else echo "status:      ${v:-(none)}"; fi
    v=$(get "$T_RESET")
    if [ -n "$v" ] && jq -e . >/dev/null 2>&1 <<<"$v"; then
        echo "lastreset:   $(jqs '[to_entries[] | "\(.key)=\(.value|tostring)"] | join(" ")' "$v")"
    else echo "lastreset:   ${v:-(none)}"; fi
    v=$(get "$T_BOOT");  echo "bootcontrol: ${v:-none}   [$T_BOOT]"
    v=$(get "$T_STATE"); echo "state:       ${v:-(none)}   [$T_STATE]"
}

publish() { # <topic> <payload> <retain true|false>
    local t="$1" p="$2" r="$3" args=()
    [ "$r" = true ] && args+=(-r)
    echo "topic:   $t"
    echo "payload: ${p:-(empty)}   retained=$r   broker=$H"
    if $DRY; then echo "(dry-run, nothing published)"; return 0; fi
    if ! $YES; then
        local a; read -r -p "Publish? [y/N] " a || a=n
        [[ "$a" =~ ^[yY]$ ]] || die "aborted"
    fi
    if [ -n "$p" ]; then mosquitto_pub "${CONN[@]}" -t "$t" "${args[@]}" -m "$p"
    else mosquitto_pub "${CONN[@]}" -t "$t" "${args[@]}" -n; fi
    echo "published."
}

case "$CMD" in
    show) show ;;
    send) publish "$T_CTRL" "$WORD${ARG:+ $ARG}" false ;;
    normal|clear) publish "$T_BOOT" "" true
        $DRY || { v=$(get "$T_BOOT"); echo "readback: ${v:-(empty, instruction cleared)}"; } ;;
    nomeasure|safe|update)
        once=$ONCE; [ "$CMD" != update ] || once=true
        publish "$T_BOOT" "$(jq -nc --arg m "$CMD" --argjson o "$once" '{mode:$m,once:$o}')" true
        $DRY || { v=$(get "$T_BOOT"); echo "readback: ${v:-(nothing retained!)}"; } ;;
esac
