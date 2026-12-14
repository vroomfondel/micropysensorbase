#!/bin/bash
# Let the UDP log lines of the nodes (scripts/udplog_receiver.py) through the local firewall.
#
#   sudo UDPLOG_NETS="192.168.1.0/24, 10.0.0.0/24" scripts/open_udplog_firewall.sh   # open udp/5140 for the node networks
#   sudo scripts/open_udplog_firewall.sh --remove   # take the rules out again
#   sudo scripts/open_udplog_firewall.sh --show     # only show the input chains
#
# Works on the nftables level (iptables on current Ubuntu is iptables-nft, so this also
# covers iptables rules): into EVERY base chain with hook "input" - in any table - one
# accept rule is inserted at the top, marked with the comment "udplog". A drop in any of
# those chains would drop the packet, so an accept in only one of them is not enough.
#
# UDPLOG_NETS (required for opening): comma-separated source networks of the nodes.
# Put your own value in a gitignored file, e.g. scripts/udplog_firewall.local.env:
#   UDPLOG_NETS="192.168.1.0/24, 10.0.0.0/24"
# which is sourced automatically if present.
#
# Not persistent: gone after a reboot (or an nft flush). Run it again then.

set -euo pipefail

LOCAL_ENV="$(dirname "$0")/udplog_firewall.local.env"
# shellcheck source=/dev/null
[ -f "$LOCAL_ENV" ] && . "$LOCAL_ENV"
PORT="${UDPLOG_PORT:-5140}"
NETS="${UDPLOG_NETS:-}"
TAG="udplog"

[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
command -v nft >/dev/null || { echo "nft not found" >&2; exit 1; }
command -v jq >/dev/null || { echo "jq not found" >&2; exit 1; }

# family table chain - of every base chain hooked into input
input_chains() {
    nft -j list chains | jq -r '.nftables[] | .chain? // empty | select(.hook == "input") | "\(.family) \(.table) \(.name) \(.policy // "accept")"'
}

remove_rules() {
    local fam tab ch
    while read -r fam tab ch _; do
        nft -a -j list chain "$fam" "$tab" "$ch" \
            | jq -r --arg t "$TAG" '.nftables[] | .rule? // empty | select(.comment == $t) | .handle' \
            | while read -r h; do
                nft delete rule "$fam" "$tab" "$ch" handle "$h"
                echo "removed rule $h from $fam $tab $ch"
            done
    done < <(input_chains)
}

show() {
    local chains
    chains=$(input_chains)
    if [ -z "$chains" ]; then
        echo "no input chains at all - nothing blocks udp/$PORT"
        return
    fi
    echo "input chains (family table chain policy):"
    printf '  %s\n' "$chains"
    while read -r fam tab ch _; do
        echo "--- $fam $tab $ch"
        nft -a list chain "$fam" "$tab" "$ch" | sed -n '/hook input/,$p' | head -30
    done <<< "$chains"
}

case "${1:-}" in
    --show) show; exit 0 ;;
    --remove) remove_rules; exit 0 ;;
    "") ;;
    *) echo "usage: $0 [--show|--remove]" >&2; exit 1 ;;
esac

[ -n "$NETS" ] || { echo "UDPLOG_NETS not set (env or $LOCAL_ENV), e.g. UDPLOG_NETS=\"192.168.1.0/24\"" >&2; exit 1; }

chains=$(input_chains)
if [ -z "$chains" ]; then
    echo "no input chains at all - nothing blocks udp/$PORT, nothing to do"
    exit 0
fi

remove_rules   # idempotent: no duplicates when run twice
while read -r fam tab ch pol; do
    case "$fam" in
        ip|inet) ;;
        *) echo "skipping $fam $tab $ch (not ip/inet)"; continue ;;
    esac
    nft insert rule "$fam" "$tab" "$ch" ip saddr "{ $NETS }" udp dport "$PORT" counter accept comment "\"$TAG\""
    echo "opened udp/$PORT from { $NETS } in $fam $tab $ch (policy $pol)"
done <<< "$chains"

echo
echo "check: the counters of the udplog rules rise once a node sends:"
echo "  sudo nft -a list ruleset | grep udplog"
