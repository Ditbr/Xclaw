#!/usr/bin/env bash
set -euo pipefail

wan_iface=${XCLAW_WAN_IFACE:-eth0}
for resolver in 100.100.2.136/32 100.100.2.138/32 100.100.100.200/32; do
    rule=(-i "$wan_iface" -s "$resolver" -m conntrack --ctstate ESTABLISHED
          -m comment --comment xclaw-vpc-resolver -j ACCEPT)
    # Tailscale can move its INPUT jump ahead of existing rules on restart.
    while iptables -w -C INPUT "${rule[@]}" 2>/dev/null; do
        iptables -w -D INPUT "${rule[@]}"
    done
    iptables -w -I INPUT 1 "${rule[@]}"
done
