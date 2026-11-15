"""Egress: observe (and in `block` mode stop) traffic from inside a cluster to the outside.

Two layers, chosen by the egress PoC (docs/poc-findings/egress.md), on both profiles, without
Istio and without a NetworkPolicy-capable CNI:

**DNS (names, by pod).** CoreDNS logs every query (`log` in the main `.:53` block; the client
address is the pod IP). The host-side parser keeps only names outside the environment: not
the cluster domain, the runtime's domain (`dns.podman`), node names, the in-cluster aliases
and exposed hostnames, or the allowlist. The node's search domains get their own server
blocks so that search-list expansions of in-environment names (`ghes.acme.test.corp.example`)
are answered locally (NXDOMAIN) instead of leaking to the host resolver. In `block` mode the
main block forwards to a local `template` server that answers NXDOMAIN, and only the
environment's own names and the allowlisted names keep a `forward` to the runtime resolver:
lookups of outside names fail at once and are still logged.

**Packets (backstop for traffic that never does DNS).** Inside each node, with the node's own
`iptables`/`ip6tables` wrapper, a `MOCKYARD-EGRESS` chain is appended to FORWARD (pod
traffic) and OUTPUT (node and hostNetwork traffic), after kube-proxy's rules. Established
flows, loopback, the cluster's pod and service subnets, the runtime network's subnets
(other nodes, the gateway), link-local, multicast and the allowlist RETURN; every other new
flow is recorded in a `hashlimit` table per (source, destination, port), which
`/proc/net/ipt_hashlimit/mockyard-*` lists with a packet count (no LOG target: it is silent
in a node's network namespace). In `block` mode the flow is then rejected (TCP reset, ICMP
otherwise): it fails fast and is still recorded.

`collect()` reads both into a per-cluster report kept on the host
(`.mockyard/<env>/egress/<cluster>.json`); `Environment` projects it into the state folder
(`clusters/<cluster>/egress`) through the control journal.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mockyard.core.errors import MockyardError

CLUSTER_DOMAINS = ("cluster.local", "in-addr.arpa", "ip6.arpa")
RUNTIME_DOMAINS = {"podman": "dns.podman", "docker": ""}
HOST_GATEWAY_NAMES = ("host.containers.internal", "host.docker.internal", "localhost")
BLOCK_PORT = 5300
CHAIN = "MOCKYARD-EGRESS"
ACT_CHAIN = "MOCKYARD-EGRESS-ACT"
TABLES = ("mockyard-tcp", "mockyard-udp", "mockyard-other")
ALWAYS_INTERNAL_V4 = ("127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "255.255.255.255/32")
ALWAYS_INTERNAL_V6 = ("::1/128", "fe80::/10", "ff00::/8")


# -- allowlist ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Allowlist:
    hosts: tuple[str, ...] = ()
    """Hostnames; each also allows its subdomains."""
    cidrs: tuple[str, ...] = ()

    @classmethod
    def parse(cls, entries: Iterable[str]) -> Allowlist:
        hosts, cidrs = [], []
        for e in entries:
            entry = e.strip().lower().removeprefix("*.").rstrip(".")
            try:
                cidrs.append(str(ipaddress.ip_network(entry, strict=False)))
            except ValueError:
                hosts.append(entry)
        return cls(tuple(dict.fromkeys(hosts)), tuple(dict.fromkeys(cidrs)))

    def allows_name(self, name: str) -> bool:
        n = name.lower().rstrip(".")
        return any(n == h or n.endswith("." + h) for h in self.hosts)

    def allows_ip(self, ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in ipaddress.ip_network(c) for c in self.cidrs)


def validate_allow_entry(entry: str) -> str:
    e = entry.strip()
    try:
        ipaddress.ip_network(e, strict=False)
        return e
    except ValueError:
        pass
    host = e.removeprefix("*.").rstrip(".")
    if not re.match(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]"
                    r"{0,61}[a-z0-9])?)*$", host.lower()):
        raise ValueError(f"{entry!r} is neither a hostname nor a CIDR")
    return e


# -- the per-cluster policy --------------------------------------------------------------------
@dataclass(frozen=True)
class EgressPolicy:
    mode: str  # report | block | off
    allow: Allowlist
    internal_names: tuple[str, ...]
    """Names answered inside the cluster (aliases, exposed hostnames)."""
    node_names: tuple[str, ...]
    """Every node of the environment (resolved by the runtime's DNS)."""
    search_domains: tuple[str, ...] = ()
    """The node's resolv.conf search list (runtime domain first, then the host's)."""
    runtime_domain: str = "dns.podman"
    internal_cidrs: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    def is_internal_name(self, name: str) -> bool:
        n = name.lower().rstrip(".")
        if not n or n in HOST_GATEWAY_NAMES or n in self.node_names or n in self.internal_names:
            return True
        domains = (*CLUSTER_DOMAINS, *( (self.runtime_domain,) if self.runtime_domain else ()))
        return any(n == d or n.endswith("." + d) for d in domains)

    def classify(self, name: str) -> str | None:
        """The external name a query stands for, or None when it is internal, allowlisted, or
        a search-list expansion of an internal name or of a fully qualified name (whose
        absolute query is logged by itself)."""
        n = name.lower().rstrip(".")
        if self.is_internal_name(n) or self.allow.allows_name(n):
            return None
        for d in self.search_domains:
            if d == self.runtime_domain:
                continue
            if n.endswith("." + d):
                prefix = n[: -len(d) - 1]
                if self.is_internal_name(prefix) or "." in prefix:
                    return None
        return n


# -- CoreDNS -----------------------------------------------------------------------------------
LOG_MARK = "    log  # mockyard egress"
FWD_BEGIN = "    # BEGIN mockyard egress forward (block mode; the original is kept below)"
FWD_END = "    # END mockyard egress forward"
SECTION_BEGIN = "# BEGIN mockyard egress (do not edit)"
SECTION_END = "# END mockyard egress"
_SECTION_RE = re.compile(rf"\n*{re.escape(SECTION_BEGIN)}\n.*?{re.escape(SECTION_END)}\n?",
                         re.DOTALL)
_FWD_RE = re.compile(rf"{re.escape(FWD_BEGIN)}\n(?P<body>.*?){re.escape(FWD_END)}\n", re.DOTALL)
_MAIN_FORWARD_RE = re.compile(r"^(?P<indent>[ \t]*)forward \. /etc/resolv\.conf(?:[ \t]*\{[^}]*\})?"
                              r"[ \t]*\n", re.MULTILINE)


def strip_egress(corefile: str) -> str:
    """Undo every egress edit (idempotent)."""
    text = _SECTION_RE.sub("\n", corefile)
    text = text.replace(LOG_MARK + "\n", "")

    def restore(m: re.Match[str]) -> str:
        lines = [ln for ln in m.group("body").splitlines() if ln.startswith("    #|")]
        return "".join(ln[len("    #|"):] + "\n" for ln in lines)

    text = _FWD_RE.sub(restore, text)
    return text.rstrip("\n") + "\n"


def _main_block_span(corefile: str) -> tuple[int, int]:
    m = re.search(r"^\.:53\s*\{[ \t]*\n", corefile, re.MULTILINE)
    if m is None:
        raise MockyardError("the CoreDNS Corefile has no `.:53 {` server block")
    end = corefile.find("\n}", m.end())
    return m.end(), (end if end >= 0 else len(corefile))


def _rx(name: str) -> str:
    return name.replace(".", "[.]")


def _expansion_template(names: Sequence[str], domain: str, *, fallthrough: bool) -> list[str]:
    if not names:
        return []
    alt = "|".join(_rx(n) for n in sorted(set(names)))
    lines = ["    template ANY ANY {", f'        match "^({alt})[.]{_rx(domain)}[.]$"',
             "        rcode NXDOMAIN"]
    if fallthrough:
        lines.append("        fallthrough")
    return [*lines, "    }"]


def egress_corefile(corefile: str, policy: EgressPolicy, *,
                    taken_zones: Sequence[str] = ()) -> str:
    """Apply `policy` to a Corefile (after removing any earlier egress edit).

    `taken_zones` are zones that already have a server block (exposed hostnames); they are
    not declared again."""
    text = strip_egress(corefile)
    if not policy.enabled:
        return text
    start, end = _main_block_span(text)
    main = text[start:end]
    main = LOG_MARK + "\n" + main
    if policy.mode == "block":
        m = _MAIN_FORWARD_RE.search(main)
        if m is None:
            raise MockyardError("the CoreDNS main block has no `forward . /etc/resolv.conf`; "
                                "cannot apply egress block mode")
        kept = "".join("    #|" + ln + "\n" for ln in m.group(0).rstrip("\n").splitlines())
        repl = (f"{FWD_BEGIN}\n{kept}    forward . 127.0.0.1:{BLOCK_PORT}\n{FWD_END}\n")
        main = main[: m.start()] + repl + main[m.end():]
    text = text[:start] + main + text[end:]
    taken = {z.lower().rstrip(".") for z in taken_zones}
    blocks: list[str] = []
    internal = list(policy.internal_names)
    for d in policy.search_domains:
        if d in taken:
            continue
        lines = [f"{d}:53 {{", "    errors"]
        is_runtime = d == policy.runtime_domain
        if not is_runtime:
            lines.append("    log")
        if policy.mode == "block" and not is_runtime:
            lines += ["    template ANY ANY {", "        rcode NXDOMAIN", "    }"]
        else:
            lines += _expansion_template(internal, d, fallthrough=True)
            if policy.mode == "block":  # runtime domain: node names are single labels
                lines += ["    template ANY ANY {",
                          f'        match "^[^.]+[.].+[.]{_rx(d)}[.]$"',
                          "        rcode NXDOMAIN", "        fallthrough", "    }"]
            lines += ["    forward . /etc/resolv.conf", "    cache 30"]
        blocks.append("\n".join([*lines, "}"]))
        taken.add(d)
    if policy.mode == "block":
        zones = [z for z in dict.fromkeys([*policy.node_names, *HOST_GATEWAY_NAMES[:2],
                                           *policy.allow.hosts]) if z not in taken]
        if zones:
            blocks.append("\n".join([" ".join(f"{z}:53" for z in zones) + " {", "    errors",
                                     "    forward . /etc/resolv.conf", "    cache 30", "}"]))
        blocks.append("\n".join([f".:{BLOCK_PORT} {{", "    bind 127.0.0.1",
                                 "    template ANY ANY {", "        rcode NXDOMAIN", "    }",
                                 "}"]))
    if blocks:
        text = text.rstrip("\n") + "\n\n" + SECTION_BEGIN + "\n" + "\n".join(blocks) + "\n" \
            + SECTION_END + "\n"
    return text


def search_domains(resolv_conf: str) -> list[str]:
    out: list[str] = []
    for line in resolv_conf.splitlines():
        parts = line.split()
        if parts and parts[0] in ("search", "domain"):
            out += [p.lower().rstrip(".") for p in parts[1:]]
    return [d for d in dict.fromkeys(out) if d and not d.endswith(CLUSTER_DOMAINS)]


# -- packet rules ------------------------------------------------------------------------------
def rules_script(mode: str, internal_cidrs: Sequence[str], allow: Allowlist) -> str:
    """Shell script for the node (its own iptables wrapper); idempotent: a no-op when the
    rules carry the same fingerprint, so the hashlimit tables (the report) survive."""
    v4 = [c for c in internal_cidrs if ":" not in c] + list(ALWAYS_INTERNAL_V4)
    v6 = [c for c in internal_cidrs if ":" in c] + list(ALWAYS_INTERNAL_V6)
    a4 = [c for c in allow.cidrs if ":" not in c]
    a6 = [c for c in allow.cidrs if ":" in c]
    spec = json.dumps([mode, v4, v6, a4, a6, list(allow.hosts)])
    fp = hashlib.sha256(spec.encode()).hexdigest()[:16]
    lines = ["set -e"]
    if mode == "off":
        for ipt in ("iptables", "ip6tables"):
            lines += [
                f"while {ipt} -D FORWARD -j {CHAIN} 2>/dev/null; do :; done",
                f"while {ipt} -D OUTPUT -j {CHAIN} 2>/dev/null; do :; done",
                f"{ipt} -F {CHAIN} 2>/dev/null || true", f"{ipt} -X {CHAIN} 2>/dev/null || true",
                f"{ipt} -F {ACT_CHAIN} 2>/dev/null || true",
                f"{ipt} -X {ACT_CHAIN} 2>/dev/null || true",
            ]
        return "\n".join(lines) + "\n"
    lines.append(f'if iptables -S {CHAIN} 2>/dev/null | grep -q "mockyard-egress {fp}"; then '
                 "echo unchanged; exit 0; fi")
    hl = ("-m hashlimit --hashlimit-upto 1/hour --hashlimit-burst 10000 "
          "--hashlimit-htable-expire 86400000")
    for ipt, internal, allowed, fam in (("iptables", v4, a4, "4"), ("ip6tables", v6, a6, "6")):
        lines += [
            f"{ipt} -N {CHAIN} 2>/dev/null || {ipt} -F {CHAIN}",
            f"{ipt} -N {ACT_CHAIN} 2>/dev/null || {ipt} -F {ACT_CHAIN}",
            f'{ipt} -A {CHAIN} -m comment --comment "mockyard-egress {fp}"',
            f"{ipt} -A {CHAIN} -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN",
            f"{ipt} -A {CHAIN} -o lo -j RETURN",
        ]
        lines += [f"{ipt} -A {CHAIN} -d {c} -j RETURN" for c in [*internal, *allowed]]
        for host in allow.hosts:  # resolved in the node at apply time (documented limit)
            kind = "ahostsv4" if fam == "4" else "ahostsv6"
            lines.append(f"for ip in $(getent {kind} {host} | awk '{{print $1}}' | sort -u); do "
                         f"{ipt} -A {CHAIN} -d $ip -j RETURN; done")
        for proto in ("tcp", "udp"):
            lines += [
                f"{ipt} -A {CHAIN} -p {proto} {hl} --hashlimit-mode srcip,dstip,dstport "
                f"--hashlimit-name mockyard-{proto}",
                f"{ipt} -A {CHAIN} -p {proto} -j {ACT_CHAIN}",
                f"{ipt} -A {CHAIN} -p {proto} -j RETURN",
            ]
        lines += [f"{ipt} -A {CHAIN} {hl} --hashlimit-mode srcip,dstip "
                  "--hashlimit-name mockyard-other",
                  f"{ipt} -A {CHAIN} -j {ACT_CHAIN}"]
        if mode == "block":
            lines += [f"{ipt} -A {ACT_CHAIN} -p tcp -j REJECT --reject-with tcp-reset",
                      f"{ipt} -A {ACT_CHAIN} -j REJECT"]
        lines += [f"{ipt} -C {chain} -j {CHAIN} 2>/dev/null || {ipt} -A {chain} -j {CHAIN}"
                  for chain in ("FORWARD", "OUTPUT")]
    lines.append("echo applied")
    return "\n".join(lines) + "\n"


READ_TABLES = ("for f in /proc/net/ipt_hashlimit/mockyard-* /proc/net/ip6t_hashlimit/mockyard-*; "
               'do [ -f "$f" ] && sed "s|^|$(basename $f) |" "$f"; done; true')


@dataclass(frozen=True)
class Flow:
    table: str
    src: str
    dst: str
    port: int | None
    packets: int
    expires_in: int

    @property
    def protocol(self) -> str:
        return self.table.removeprefix("mockyard-")


def parse_hashlimit(text: str) -> list[Flow]:
    """Lines `<table> <expires s> <src>:<sport>-><dst>:<dport> <credit> <cap> <cost>`."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6 or "->" not in parts[2]:
            continue
        table, left, flow, credit, cap, cost = parts[:6]
        src, _, dst = flow.partition("->")
        sip, _, _ = src.rpartition(":")
        dip, _, dport = dst.rpartition(":")
        try:
            used = (int(cap) - int(credit)) / int(cost) if int(cost) else 1
            port = int(dport)
        except ValueError:
            continue
        out.append(Flow(table, sip.strip("[]"), dip.strip("[]"),
                        port if table != "mockyard-other" and port else None,
                        max(1, round(used)), int(left)))
    return out


# -- CoreDNS query log -------------------------------------------------------------------------
_LOG_RE = re.compile(
    r'^(?P<ts>\S+) \[INFO\] (?P<ip>\[?[0-9a-fA-F.:]+?\]?):\d+ - \d+ "(?P<type>\S+) IN '
    r'(?P<name>\S+) (?P<proto>udp|tcp) [^"]*" (?P<rcode>[A-Z]+)')


@dataclass(frozen=True)
class Query:
    ts: str
    client: str
    qtype: str
    name: str
    proto: str
    rcode: str


def parse_coredns_log(text: str) -> list[Query]:
    """Lines of `kubectl logs --timestamps` of a CoreDNS pod with the `log` plugin."""
    out = []
    for line in text.splitlines():
        m = _LOG_RE.match(line.strip())
        if m:
            out.append(Query(m["ts"], m["ip"].strip("[]"), m["type"], m["name"].rstrip("."),
                             m["proto"], m["rcode"]))
    return out


def ts_key(ts: str) -> tuple[str, int]:
    """Sortable form of an RFC 3339 timestamp with up to nanoseconds."""
    base, _, frac = ts.rstrip("Z").partition(".")
    return base, int((frac + "000000000")[:9]) if frac.isdigit() else 0


# -- the report --------------------------------------------------------------------------------
@dataclass
class Attempt:
    destination: str
    kind: str  # dns | ip
    port: int | None
    protocol: str
    namespace: str
    pod: str
    count: int = 0
    first_seen: str = ""
    last_seen: str = ""
    blocked: bool = False
    rcodes: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return "|".join([self.kind, self.destination, str(self.port or ""), self.protocol,
                         self.namespace, self.pod])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def __str__(self) -> str:
        where = f"{self.namespace}/{self.pod}" if self.namespace else self.pod or "?"
        port = f":{self.port}" if self.port else ""
        verdict = " (blocked)" if self.blocked else ""
        return f"{self.destination}{port}/{self.protocol} from {where} x{self.count}{verdict}"


@dataclass
class EgressReport:
    cluster: str
    mode: str
    attempts: dict[str, Attempt] = field(default_factory=dict)
    watermarks: dict[str, str] = field(default_factory=dict)
    flows: dict[str, int] = field(default_factory=dict)
    ips: dict[str, list[str]] = field(default_factory=dict)
    """Pod IP -> [namespace, pod], remembered across collections (pods come and go)."""

    def sorted_attempts(self) -> list[Attempt]:
        return sorted(self.attempts.values(), key=lambda a: (a.first_seen, a.key))

    def to_dict(self) -> dict[str, Any]:
        return {"cluster": self.cluster, "mode": self.mode,
                "attempts": [a.to_dict() for a in self.sorted_attempts()]}

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {**self.to_dict(), "watermarks": self.watermarks, "flows": self.flows,
                "ips": self.ips}
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path, cluster: str, mode: str) -> EgressReport:
        if not path.is_file():
            return cls(cluster, mode)
        try:
            data = json.loads(path.read_text())
        except ValueError:
            return cls(cluster, mode)
        rep = cls(cluster, mode, watermarks=dict(data.get("watermarks", {})),
                  flows={k: int(v) for k, v in data.get("flows", {}).items()},
                  ips={k: list(v) for k, v in data.get("ips", {}).items()})
        for raw in data.get("attempts", []):
            a = Attempt(**raw)
            rep.attempts[a.key] = a
        return rep

    def _add(self, a: Attempt, n: int, ts: str, rcode: str | None = None) -> None:
        cur = self.attempts.get(a.key)
        if cur is None:
            cur = a
            cur.first_seen = ts
            self.attempts[a.key] = cur
        cur.count += n
        cur.last_seen = max(cur.last_seen, ts)
        cur.blocked = cur.blocked or a.blocked
        if rcode and rcode not in cur.rcodes:
            cur.rcodes.append(rcode)

    def source(self, ip: str, pods: Mapping[str, tuple[str, str]],
               node_ips: Sequence[str]) -> tuple[str, str]:
        if ip in pods:
            self.ips[ip] = list(pods[ip])
            return pods[ip]
        if ip in node_ips:
            return "", "node (or a hostNetwork pod)"
        known = self.ips.get(ip)
        return (known[0], known[1]) if known else ("", f"unknown pod {ip}")

    def add_queries(self, pod: str, queries: Sequence[Query], policy: EgressPolicy,
                    pods: Mapping[str, tuple[str, str]], node_ips: Sequence[str]) -> int:
        mark = self.watermarks.get(pod)
        added = 0
        for q in queries:
            if mark is not None and ts_key(q.ts) <= ts_key(mark):
                continue
            mark = q.ts if mark is None or ts_key(q.ts) > ts_key(mark) else mark
            if q.client.startswith("127.") or q.client == "::1":
                continue
            dest = policy.classify(q.name)
            if dest is None:
                continue
            ns, name = self.source(q.client, pods, node_ips)
            blocked = policy.mode == "block" and q.rcode == "NXDOMAIN"
            self._add(Attempt(dest, "dns", 53, q.proto, ns, name, blocked=blocked), 1, q.ts,
                      q.rcode)
            added += 1
        if mark is not None:
            self.watermarks[pod] = mark
        return added

    def add_flows(self, flows: Sequence[Flow], policy: EgressPolicy,
                  pods: Mapping[str, tuple[str, str]], node_ips: Sequence[str],
                  now: str) -> int:
        added = 0
        for f in flows:
            if policy.allow.allows_ip(f.dst):
                continue
            fkey = f"{f.table}|{f.src}|{f.dst}|{f.port or ''}"
            before = self.flows.get(fkey, 0)
            delta = f.packets - before if f.packets >= before else f.packets
            self.flows[fkey] = f.packets
            if delta <= 0:
                continue
            ns, name = self.source(f.src, pods, node_ips)
            self._add(Attempt(f.dst, "ip", f.port, f.protocol, ns, name,
                              blocked=policy.mode == "block"), delta, now)
            added += 1
        return added


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def pod_ips(pods_json: Mapping[str, Any]) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """podIP -> (namespace, name) for pods with their own IP; the hostNetwork pods' IPs."""
    pods: dict[str, tuple[str, str]] = {}
    host: list[str] = []
    for p in pods_json.get("items", []):
        meta, spec, st = p.get("metadata", {}), p.get("spec", {}), p.get("status", {})
        ips = [i.get("ip") for i in st.get("podIPs") or []] or [st.get("podIP")]
        for ip in ips:
            if not ip:
                continue
            if spec.get("hostNetwork"):
                host.append(ip)
            else:
                pods[ip] = (meta.get("namespace", ""), meta.get("name", ""))
    return pods, sorted(set(host))
