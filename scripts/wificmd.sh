#!/bin/bash
# Send a wifi command to a running node and show its answer (wififeed).
#
#   scripts/wificmd.sh mynode rescan               # switch only if a better wifi/AP is visible
#   scripts/wificmd.sh mynode rescan best          # any stronger AP of the same SSID (1 dB)
#   scripts/wificmd.sh mynode rescan 3             # minimum gain 3 dB for this call
#   scripts/wificmd.sh mynode switch wifi2         # forced: slot, "SSID with spaces" or bssid
#   scripts/wificmd.sh mynode rescan --dry-run     # print topics/payload only
#
# Commands: rescan [best|<dB>] | switch <target>
# Options:  --timeout <s> (default 90)  --config <file>  --dry-run  --raw  -h|--help
# Default config: esp32config.<hostname>.local.json, else esp32config.local.json
# Topics (clientid = esp32_<mac>) come from .mosquitto.{control,wifi}feed if present,
# else esp32/<clientid>/{control,wifi}. Both messages are non-retained.

set -euo pipefail
cd "$(dirname "$0")/.."

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; }

CONFIG=""; DRY=false; RAW=false; TIMEOUT=90
POS=()
while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --dry-run) DRY=true ;;
        --raw) RAW=true ;;
        --timeout) [ $# -ge 2 ] || die "--timeout needs seconds"; TIMEOUT="$2"; shift ;;
        --config) [ $# -ge 2 ] || die "--config needs a file"; CONFIG="$2"; shift ;;
        -*) die "unknown option $1 (see --help)" ;;
        *) POS+=("$1") ;;
    esac
    shift
done
[ ${#POS[@]} -ge 2 ] || { usage >&2; die "need <hostname> <command>"; }
NAME="${POS[0]}"; CMD="${POS[1]}"; ARG="${POS[2]:-}"
[ ${#POS[@]} -le 3 ] || die "unexpected argument ${POS[3]}"
[[ "$NAME" =~ ^[A-Za-z0-9_.-]+$ ]] || die "invalid hostname \"$NAME\""
[[ "$TIMEOUT" =~ ^[0-9]+$ ]] && [ "$TIMEOUT" -gt 0 ] || die "invalid timeout \"$TIMEOUT\""
if [[ "$ARG" =~ [[:cntrl:]] ]]; then die "invalid argument (control character)"; fi
case "$CMD" in
    rescan) WORD=rescanwifi
        if [ -n "$ARG" ] && ! [[ "$ARG" =~ ^(best|[0-9]+)$ ]]; then die "rescan argument must be \"best\" or a number of dB"; fi ;;
    switch) WORD=switchap; [ -n "$ARG" ] || die "usage: switch <slot|ssid|bssid>" ;;
    *) die "unknown command \"$CMD\" (rescan|switch)" ;;
esac
PAYLOAD="$WORD${ARG:+ $ARG}"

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
T_CTRL=$(topic controlfeed 'esp32/{clientid}/control')
T_WIFI=$(topic wififeed 'esp32/{clientid}/wifi')

H=$(jq -r '.mosquitto.MOSQUITTO_HOST // empty' "$CONFIG"); PORT=$(jq -r '.mosquitto.MOSQUITTO_PORT // 1883' "$CONFIG")
U=$(jq -r '.mosquitto.MOSQUITTO_USERNAME // empty' "$CONFIG"); P=$(jq -r '.mosquitto.MOSQUITTO_PASSWORD // empty' "$CONFIG")
[ -n "$H" ] || die "no .mosquitto.MOSQUITTO_HOST in $CONFIG"
AUTH=(); [ -z "$U" ] || AUTH=(-u "$U" -P "$P")
CONN=(-h "$H" -p "$PORT" "${AUTH[@]}")

echo "== $NAME ($CLIENTID) on $H =="
echo "send:    $PAYLOAD   [$T_CTRL]"
echo "answer:  [$T_WIFI]   timeout=${TIMEOUT}s"
if $DRY; then echo "(dry-run, nothing published)"; exit 0; fi

OUT=$(mktemp); trap 'rm -f "$OUT"; [ -z "${SUB:-}" ] || kill "$SUB" 2>/dev/null || true' EXIT
# subscribe first: the answer is not retained
mosquitto_sub "${CONN[@]}" -t "$T_WIFI" -C 1 -W "$TIMEOUT" >"$OUT" 2>/dev/null &
SUB=$!
sleep 1
kill -0 "$SUB" 2>/dev/null || die "could not subscribe to $T_WIFI on $H"
mosquitto_pub "${CONN[@]}" -t "$T_CTRL" -m "$PAYLOAD"
echo "sent, waiting ..."
wait "$SUB" || true
SUB=""

ANSWER=$(cat "$OUT")
if [ -z "$ANSWER" ]; then
    echo "no answer within ${TIMEOUT}s. Possible causes: node offline, node still runs code without" >&2
    echo "rescanwifi/switchap, or the command was dropped by wifi_action_min_interval_s." >&2
    exit 3
fi
if $RAW || ! jq -e . >/dev/null 2>&1 <<<"$ANSWER"; then echo "$ANSWER"; exit 0; fi

jq -r '
  def ap: if . == null then "?" else "\(.slot // "?") \(.ssid // "?")\(if .bssid then " " + .bssid else "" end) rssi=\(.rssi // "?")" end;
  "action:    \(.action)\(if .arg then " " + .arg else "" end)",
  "switched:  \(.switched)   (\(.reason // "-"))",
  "from:      \(.from | ap)",
  (if .to then "to:        \(.to | ap)" else empty end),
  (if .min_gain_db != null then "min gain:  \(.min_gain_db) dB" else empty end),
  (if .candidates then "seen:      " + ([.candidates[] | "\(.[0])=\(.[1])(\(.[2] // "not seen"))"] | join(", ")) else empty end)
' <<<"$ANSWER"
