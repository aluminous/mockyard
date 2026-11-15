#!/bin/sh
# Packet backstop inside a Kind node: usage rules.sh <report|block> <internal CIDRs...>
# Uses the node's own iptables wrapper; counts NEW connections per (src, dst, dport) in
# hashlimit tables (/proc/net/ipt_hashlimit/mockyard-*), never the LOG target.
set -e
mode=$1; shift
for ipt in iptables ip6tables; do
  $ipt -N MOCKYARD-EGRESS 2>/dev/null || $ipt -F MOCKYARD-EGRESS
  $ipt -N MOCKYARD-EGRESS-ACT 2>/dev/null || $ipt -F MOCKYARD-EGRESS-ACT
  $ipt -A MOCKYARD-EGRESS -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
  $ipt -A MOCKYARD-EGRESS -o lo -j RETURN
done
for c in "$@"; do
  case $c in *:*) ip6tables -A MOCKYARD-EGRESS -d $c -j RETURN ;; *) iptables -A MOCKYARD-EGRESS -d $c -j RETURN ;; esac
done
for ipt in iptables ip6tables; do
  t=ipt; [ $ipt = ip6tables ] && t=ip6t
  hl="-m hashlimit --hashlimit-upto 1/hour --hashlimit-burst 10000 --hashlimit-htable-expire 86400000"
  # A hashlimit match without a target only records the flow (its table is the report);
  # then the action chain (empty in report mode, REJECT in block mode), then RETURN.
  for p in tcp udp; do
    $ipt -A MOCKYARD-EGRESS -p $p $hl --hashlimit-mode srcip,dstip,dstport --hashlimit-name mockyard-$p
    $ipt -A MOCKYARD-EGRESS -p $p -j MOCKYARD-EGRESS-ACT
    $ipt -A MOCKYARD-EGRESS -p $p -j RETURN
  done
  $ipt -A MOCKYARD-EGRESS $hl --hashlimit-mode srcip,dstip --hashlimit-name mockyard-other
  $ipt -A MOCKYARD-EGRESS -j MOCKYARD-EGRESS-ACT
  if [ "$mode" = block ]; then
    $ipt -A MOCKYARD-EGRESS-ACT -p tcp -j REJECT --reject-with tcp-reset
    $ipt -A MOCKYARD-EGRESS-ACT -j REJECT
  fi
  for chain in FORWARD OUTPUT; do
    $ipt -C $chain -j MOCKYARD-EGRESS 2>/dev/null || $ipt -A $chain -j MOCKYARD-EGRESS
  done
done
