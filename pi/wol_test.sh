#!/usr/bin/env bash
# One-shot Wake-on-LAN test, run detached on the Pi while the PC goes to sleep.
# It deliberately sends NO pings while the PC sleeps. If "wake on pattern match"
# is ever re-enabled on the NIC, a ping could wake the PC and fake a pass.
#   usage: wol_test.sh <wait-seconds-before-packet>
set -u
cd "$(dirname "$0")"
MAC=$(sed -n "s/^PC_MAC=//p" pc-waker.env)   # the wired NIC from pc-waker.env
WAIT=${1:-120}
log() { echo "$(date '+%F %T') $*"; }

log "armed; waiting ${WAIT}s without touching the PC"
sleep "$WAIT"
log "sending magic packet"
python3 wol.py "$MAC" --broadcast 192.168.3.255 --source-ip 192.168.3.4
start=$(date +%s)
# find-pc locates the PC by MAC (its DHCP address may change) and pings it.
while (( $(date +%s) - start < 180 )); do
  if found=$(python3 server.py find-pc); then
    log "PC answered ping $(( $(date +%s) - start ))s after the packet ($found)"
    exit 0
  fi
  sleep 3
done
log "FAIL: no ping reply within 180s"
exit 1
