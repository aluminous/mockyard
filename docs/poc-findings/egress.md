# PoC finding: observing and blocking egress from Kind clusters (M0 item 6, M9)

Date: 2026-11-13. Code: `pocs/egress/` (`run.py`, `probe.py`, `rules.sh`). Run:
`uv run pocs/egress/run.py` (about 6 minutes; exits 0; deletes everything named `m9poc*`).
Last run: `PASS: all expectations held` on both profiles (`pocs/egress/out/run2.log`).

## Question

Which mechanism reliably (a) observes and (b) blocks traffic that pods start towards
destinations outside the environment, without touching Istio and without a NetworkPolicy
capable CNI (Kind's kindnet has none)? It must keep in-environment traffic working: node to
node (cross-cluster API access, NodePorts), the runtime's DNS on the network gateway.

## Setup and versions

| Item | modern | legacy |
|---|---|---|
| Kind / node | 0.31.0, kindest/node v1.31.14 | 0.17.0, kindest/node v1.21.14 |
| CoreDNS | 1.11.3 | 1.8.0 |
| iptables in the node | 1.8.9 (legacy backend) | 1.8.7 (legacy backend) |
| Node `/etc/resolv.conf` | `search dns.podman tail353b6.ts.net`, `nameserver 10.89.1.1` | same |

Podman 5.8.2 (rootful applehv machine), one network `mockyard-m9poc` (IPv4 only, the way
Mockyard creates them). A second container on the network (`m9poc-other`, alpine `nc`) stands
in for another cluster's node. The probe ran as a normal pod and as a hostNetwork pod.

Probe checks: DNS + HTTP to `example.com`; TLS to `1.1.1.1:443` (literal IP, no DNS); HTTP to
`example.org` (the allowlist entry); TCP to the other node and to the own node's API port;
UDP DNS to the gateway; a NodePort called from the other node; TCP to a public IPv6 address.

## Results

| Check (pod and hostNetwork pod) | no rules | report | block |
|---|---|---|---|
| DNS + HTTP example.com | ok | ok, logged with pod IP | NXDOMAIN in 0.01 s, logged |
| TLS to 1.1.1.1:443 | ok | ok, counted per flow | connection refused in 0.00 s, counted |
| HTTP example.org (allowlisted) | ok | ok, not counted | ok |
| other node :8080, own API :6443, gateway DNS, NodePort from the other node | ok | ok, not counted | ok |
| IPv6 to 2606:4700:4700::1111 | network unreachable (no IPv6 on the network) | same | same |

Identical on both profiles. Failures in block mode return in 0.00-0.01 s (no timeouts).

### A. CoreDNS query log: names, with the client pod IP

- `log` in the main `.:53` block prints every query, for example
  `[INFO] 10.100.0.9:57988 - 48892 "A IN example.com. udp 29 false 512" NOERROR qr,rd,ra 83 0.0005s`.
  The client address is the pod IP. hostNetwork pods (`ClusterFirstWithHostNet`) query from
  the node's address on the pod network (`10.100.0.1`), not from the node IP.
- Every lookup is logged, including the search-list expansions, so the parser must drop
  `*.cluster.local`, `*.dns.podman`, node names, in-cluster aliases and allowlisted names.
- **The host's search domain leaks.** Pods inherit the node's search list, which ends with the
  host's own domain (here Tailscale's `tail353b6.ts.net`; on a corporate machine the company's
  domain). A short or dotted name that does not resolve in the cluster domains is tried as
  `<name>.<host domain>` and forwarded to the host resolver, for in-environment names too
  (`ghes.acme.test.tail353b6.ts.net`). A server block for the host's domain fixes both the
  leak and the noise: it answers search expansions of the environment's own names NXDOMAIN
  locally (a `template` with `match` and `fallthrough`) and, in block mode, everything.
- Format and plugins are the same on CoreDNS 1.8.0 and 1.11.3 (`log`, `template`, multiple
  server blocks, `bind`).
- Logs are lost when CoreDNS restarts (every Corefile change restarts it); the collector must
  read them first. kubelet rotates container logs at 10 MiB.

### A'. Blocking by DNS

- Replacing the main block's `forward . /etc/resolv.conf` with `forward . 127.0.0.1:5300` and
  adding `.:5300 { bind 127.0.0.1; template ANY ANY { rcode NXDOMAIN } }` makes every outside
  name fail at once (NXDOMAIN), still logged in the main block with the pod IP.
- The environment's own names need a `forward` of their own: one server block for the node
  names, `host.containers.internal`/`host.docker.internal` and the allowlisted names, and the
  existing exposed-hostname blocks. `dns.podman` keeps its forward for single labels (node
  names); multi-label names under it are answered NXDOMAIN.
- Not a wall on its own: a pod can query the gateway's resolver directly (`udp-dns gateway`
  passes in block mode, because the gateway is in-environment) or use literal IPs. The packet
  rules catch the connections that follow.

### B. Packet rules in the node: counters per flow, REJECT in block mode

- The node's own `iptables`/`ip6tables` (the Kind wrapper picks the backend; both profiles use
  `legacy`) accepts a chain `MOCKYARD-EGRESS` appended to `FORWARD` (pod traffic: source is
  the pod IP, before kindnet's MASQUERADE) and to `OUTPUT` (node and hostNetwork traffic).
  Appended after kube-proxy's rules: kube-proxy only accepts established and masquerade-marked
  packets there, so new outside flows reach the chain; kube-proxy re-syncs only its `KUBE-*`
  chains, never touching ours.
- RETURN for `ctstate RELATED,ESTABLISHED`, `-o lo`, the cluster's pod and service subnets, the
  runtime network's subnets (other nodes, the gateway), link-local, multicast, broadcast, and
  allowlisted CIDRs (an allowlisted hostname is resolved in the node when the rules are
  applied).
- **Observation without LOG.** A `hashlimit` match with no target records each new flow in
  `/proc/net/ipt_hashlimit/<name>` (per network namespace, readable with `podman exec`):
  `86393 10.100.0.9:0->1.1.1.1:443 3580304993601190912 4074896245840166912 494780230800000000`.
  With `--hashlimit-mode srcip,dstip,dstport`, separate tables for TCP and UDP and a srcip,dstip
  table for the rest, every entry is source pod, destination and port. With
  `--hashlimit-upto 1/hour --hashlimit-burst 10000`, `(cap - credit) / cost` is the number of
  new-connection packets of that flow (exact to within one per hour of refill). Entries live
  for `--hashlimit-htable-expire` (one day here). LOG was not used: it is silent in non-initial
  network namespaces unless `net.netfilter.nf_log_all_netns` is set in the VM.
- A recording rule followed by a jump that RETURNs continues in the calling chain, so each
  protocol needs `record`, `-j ACT`, `-j RETURN` in that order (the first PoC run counted TCP
  twice).
- Block mode: the action chain rejects (`tcp-reset` for TCP, ICMP port unreachable otherwise);
  the flow is still recorded because the hashlimit match comes first.
- IPv6: the networks are IPv4 only, so IPv6 to the outside is unreachable anyway; the same
  chain in `ip6tables` (loopback, link-local, multicast RETURN) covers a dual-stack network.

### C. `--internal` network

- Kind creates the cluster and the node answers inside the VM, outside traffic is cut and the
  node cannot resolve outside names.
- **The host cannot reach the API server any more**: `kubectl` from macOS fails with
  `TLS handshake timeout` (the published port is accepted by gvproxy but never forwarded:
  netavark sets up no port forwarding for internal networks). Mockyard's host-side `kubectl`,
  port-forwards and the cluster backend would all break. Not usable.
- After an internal-network cluster had been deleted, one following cluster (legacy) had the
  same host-side TLS timeout once; recreating it worked. Possibly gvproxy state; not
  reproduced.

## Recommendation (implemented in M9: `src/mockyard/cluster/egress.py`)

1. **DNS layer for names, in every cluster, always on in `report`:** `log` in the main block,
   server blocks for each node search domain answering expansions of the environment's own
   names locally; `block` adds the NXDOMAIN forward target and the zone blocks for the
   environment's names and the allowlist. Collect the logs before every CoreDNS restart.
2. **Packet layer as backstop, in every node:** the `MOCKYARD-EGRESS` chain with hashlimit
   recording and, in `block`, REJECT. Re-apply idempotently (a fingerprint comment; rebuilding
   the chain empties the tables).
3. Do not use `--internal` networks.

## Not verified

- On the corporate network (the middlebox and a corporate search domain); the expected effect
  of the search-domain blocks there is the same as with Tailscale's domain here.
- Docker as the runtime (its embedded DNS 127.0.0.11 and no `dns.podman` domain).
- A dual-stack network (IPv6 rules only exercised for loopback/link-local).
- Long runs: kubelet log rotation (10 MiB) between two collections would lose DNS entries.
