#!/bin/bash
# Wait until a device shows up on MQTT (whatever network it is in), then push a
# local config to it with deploy_webrepl.sh (upload as .tmp, rename, reset).
#
#   scripts/push_config_when_online.sh mynode esp32config.mynode.local.json
#
# The device is found by its hostname in the config (the per-MAC section), its
# current IP is taken from its MQTT status message. If the push fails (e.g. the
# device reset in the middle), the next status message after its next boot is
# waited for and the push retried.

set -uo pipefail
cd "$(dirname "$0")/.."

die() { echo "ERROR: $*" >&2; exit 1; }

[ $# -ge 2 ] || die "usage: $0 <hostname> <config.local.json> [max-attempts, default 10]"
NAME="$1"; CONFIG="$2"; MAX="${3:-10}"
[ -f "$CONFIG" ] || die "$CONFIG not found"
command -v mosquitto_sub >/dev/null || die "mosquitto_sub not installed"

MAC=$(jq -r --arg n "$NAME" 'to_entries[] | select((.value|type)=="object" and .value.hostname==$n) | .key' "$CONFIG" | head -1)
[ -n "$MAC" ] || die "no section with hostname \"$NAME\" in $CONFIG"
CLIENTID="esp32_$MAC"
STATUS_TOPIC=$(jq -r '.mosquitto.statusfeed' "$CONFIG"); STATUS_TOPIC="${STATUS_TOPIC//\{clientid\}/$CLIENTID}"
H=$(jq -r .mosquitto.MOSQUITTO_HOST "$CONFIG"); PORT=$(jq -r .mosquitto.MOSQUITTO_PORT "$CONFIG")
U=$(jq -r .mosquitto.MOSQUITTO_USERNAME "$CONFIG"); P=$(jq -r .mosquitto.MOSQUITTO_PASSWORD "$CONFIG")
echo "$NAME = $MAC, watching $STATUS_TOPIC on $H"
echo "wifi order in $CONFIG: $(jq -r --arg m "$MAC" '.[$m] as $s | [1,2,3] | map(($s["wifi\(.)"] // {}).SSID // "-") | join(" > ")' "$CONFIG")"

# <extra mosquitto_sub args> -> prints the IP from the next status message
next_ip() {
    mosquitto_sub -h "$H" -p "$PORT" -u "$U" -P "$P" -t "$STATUS_TOPIC" -C 1 "$@" 2>/dev/null \
        | jq -r '.value.wifi.ip // empty' 2>/dev/null
}

# first try: the retained status, the device may well be online already
ip=$(next_ip -W 5)
for attempt in $(seq 1 "$MAX"); do
    if [ -z "$ip" ]; then
        echo "$(date +%T) waiting for $NAME to (re)boot and send a fresh status..."
        ip=$(next_ip -R)   # -R: ignore the retained (stale) message, wait for a new one
        [ -n "$ip" ] || { sleep 5; continue; }
    fi
    echo "$(date +%T) attempt $attempt/$MAX: $NAME at $ip"
    if ping -c 1 -W 3 "$ip" >/dev/null 2>&1 \
        && ./deploy_webrepl.sh --ip "$ip" "$CONFIG"; then
        echo "$(date +%T) config pushed to $NAME ($ip), device resets now"
        exit 0
    fi
    echo "$(date +%T) push to $ip failed"
    ip=""
done
die "gave up after $MAX attempts"
