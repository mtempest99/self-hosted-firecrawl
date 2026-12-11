#!/bin/sh
# Restrict Firecrawl containers to PUBLIC internet destinations.
# Networks: br-firecrawl 172.31.250.0/24 (api, browser, db, queue, gateway)
#           br-fc-llm    172.31.251.0/24 (api, ollama-bridge, searxng; browser has no access)
# - traffic within each bridge is allowed; replies to inbound LAN clients (HTTPS gateway) are allowed
# - new connections from containers to private/LAN/link-local/CGNAT/multicast/reserved ranges are rejected
#   (this also blocks routing between the two bridges)
# - containers cannot open connections to the VM host itself (INPUT), except replies
# DNS uses Docker's embedded resolver (127.0.0.11), forwarded from the host namespace, so it is unaffected.
# Idempotent: rebuilds its own chains each run. Does not touch SSH or other host rules.
set -eu
BRIDGES="br-firecrawl:172.31.250.0/24 br-fc-llm:172.31.251.0/24 br-fcc-back:172.31.252.0/24 br-fcc-llm:172.31.253.0/24"   # last two: weekly candidate test stack
IPT=iptables

$IPT -N DOCKER-USER 2>/dev/null || true
$IPT -N FC-EGRESS 2>/dev/null || true
$IPT -F FC-EGRESS
for b in $BRIDGES; do br=${b%%:*}; $IPT -A FC-EGRESS -i "$br" -o "$br" -j RETURN; done
$IPT -A FC-EGRESS -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
for d in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 \
         192.0.0.0/24 192.0.2.0/24 192.88.99.0/24 192.168.0.0/16 198.18.0.0/15 \
         198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4; do
  $IPT -A FC-EGRESS -d $d -j REJECT --reject-with icmp-net-prohibited
done
$IPT -A FC-EGRESS -j RETURN

$IPT -N FC-HOST 2>/dev/null || true
$IPT -F FC-HOST
$IPT -A FC-HOST -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
$IPT -A FC-HOST -j REJECT --reject-with icmp-host-prohibited

for b in $BRIDGES; do
  br=${b%%:*}; net=${b#*:}
  $IPT -C DOCKER-USER -s "$net" -j FC-EGRESS 2>/dev/null || $IPT -I DOCKER-USER 1 -s "$net" -j FC-EGRESS
  $IPT -C INPUT -i "$br" -j FC-HOST 2>/dev/null || $IPT -I INPUT 1 -i "$br" -j FC-HOST
  if command -v ip6tables >/dev/null 2>&1; then
    ip6tables -C FORWARD -i "$br" -j DROP 2>/dev/null || ip6tables -I FORWARD 1 -i "$br" -j DROP
    ip6tables -C INPUT -i "$br" -j DROP 2>/dev/null || ip6tables -I INPUT 1 -i "$br" -j DROP
  fi
done
echo "firecrawl egress firewall applied"
