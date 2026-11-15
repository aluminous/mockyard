# ruff: noqa: E501 (captured CoreDNS and hashlimit lines are kept verbatim)
"""M9: egress report and blocking (cluster/egress.py) without a cluster."""

from __future__ import annotations

from pathlib import Path

import pytest

from mockyard.cluster import dns
from mockyard.cluster.egress import (
    Allowlist,
    EgressPolicy,
    EgressReport,
    egress_corefile,
    parse_coredns_log,
    parse_hashlimit,
    pod_ips,
    rules_script,
    search_domains,
    strip_egress,
    validate_allow_entry,
)
from mockyard.cluster.topology import EgressSpec

KIND_COREFILE = """.:53 {
    errors
    health {
       lameduck 5s
    }
    ready
    kubernetes cluster.local in-addr.arpa ip6.arpa {
       pods insecure
       fallthrough in-addr.arpa ip6.arpa
       ttl 30
    }
    prometheus :9153
    forward . /etc/resolv.conf {
       max_concurrent 1000
    }
    cache 30
    loop
    reload
    loadbalance
}
"""


def policy(mode: str = "report", allow: tuple[str, ...] = ()) -> EgressPolicy:
    return EgressPolicy(
        mode=mode,
        allow=Allowlist.parse(allow),
        internal_names=("ghes.acme.test", "ghes", "sink.corp.test"),
        node_names=("my-x-hub-control-plane", "my-x-ta-control-plane"),
        search_domains=("dns.podman", "corp.example.com"),
        runtime_domain="dns.podman",
        internal_cidrs=("10.100.0.0/16", "10.101.0.0/16", "10.89.1.0/24"),
    )


def test_allowlist_matching() -> None:
    a = Allowlist.parse(["Example.org", "*.pypi.org", "203.0.113.0/24", "2001:db8::/32"])
    assert a.hosts == ("example.org", "pypi.org")
    assert a.cidrs == ("203.0.113.0/24", "2001:db8::/32")
    assert a.allows_name("example.org") and a.allows_name("www.example.org.")
    assert not a.allows_name("notexample.org") and not a.allows_name("example.org.evil")
    assert a.allows_name("files.pypi.org") and a.allows_ip("203.0.113.9")
    assert a.allows_ip("2001:db8::1") and not a.allows_ip("198.51.100.1")
    assert not a.allows_ip("not-an-ip")
    assert validate_allow_entry("10.0.0.0/8") == "10.0.0.0/8"
    with pytest.raises(ValueError, match="neither a hostname nor a CIDR"):
        validate_allow_entry("bad host!")
    with pytest.raises(ValueError):
        EgressSpec(allow=["http://x"])
    assert EgressSpec().mode == "report" and not EgressSpec().fail_tests


def test_classify_internal_external_and_search_expansions() -> None:
    p = policy(allow=("example.org",))
    for internal in ("kubernetes.default.svc.cluster.local", "4.3.2.1.in-addr.arpa",
                     "my-x-ta-control-plane", "my-x-ta-control-plane.dns.podman", "ghes",
                     "ghes.acme.test", "host.containers.internal", "ghes.acme.test.dns.podman",
                     # resolver noise: search expansions of internal names and of FQDNs
                     "ghes.acme.test.corp.example.com", "example.com.corp.example.com",
                     # allowlisted, with subdomains
                     "example.org", "www.example.org"):
        assert p.classify(internal) is None, internal
    assert p.classify("example.com.") == "example.com"
    # a short name that relies on the host's search domain is real egress, by its full name
    assert p.classify("artifactory.corp.example.com") == "artifactory.corp.example.com"
    assert p.classify("registry-1.docker.io") == "registry-1.docker.io"


def test_corefile_report_mode_is_idempotent_and_reversible() -> None:
    out = egress_corefile(KIND_COREFILE, policy())
    assert "    log  # mockyard egress" in out
    assert "forward . /etc/resolv.conf {" in out  # report mode keeps the main forward
    assert 'match "^(ghes|ghes[.]acme[.]test|sink[.]corp[.]test)[.]corp[.]example[.]com[.]$"' \
        in out
    assert "corp.example.com:53 {\n    errors\n    log\n" in out
    assert "dns.podman:53 {\n    errors\n    template" in out  # internal domain: no log
    assert egress_corefile(out, policy()) == out
    assert strip_egress(out) == KIND_COREFILE
    assert egress_corefile(out, policy("off")) == KIND_COREFILE


def test_corefile_block_mode() -> None:
    out = egress_corefile(KIND_COREFILE, policy("block", ("example.org",)),
                          taken_zones=["sink.corp.test"])
    assert "    forward . 127.0.0.1:5300\n" in out
    assert "    #|    forward . /etc/resolv.conf {\n    #|       max_concurrent 1000\n" in out
    assert ".:5300 {\n    bind 127.0.0.1\n    template ANY ANY {\n        rcode NXDOMAIN" in out
    zones = ("my-x-hub-control-plane:53 my-x-ta-control-plane:53 host.containers.internal:53 "
             "host.docker.internal:53 example.org:53 {")
    assert zones in out
    assert "sink.corp.test:53" not in out  # an exposed hostname has its own block already
    # the host's search domain answers NXDOMAIN; the runtime one forwards single labels only
    assert "corp.example.com:53 {\n    errors\n    log\n    template ANY ANY {\n        rcode " \
        "NXDOMAIN\n    }\n}" in out
    assert 'match "^[^.]+[.].+[.]dns[.]podman[.]$"' in out
    assert egress_corefile(out, policy("block", ("example.org",)),
                           taken_zones=["sink.corp.test"]) == out
    back = egress_corefile(out, policy("report"))
    assert back == egress_corefile(KIND_COREFILE, policy("report"))
    assert strip_egress(out) == KIND_COREFILE


def test_egress_and_dns_rewrites_compose_in_one_change() -> None:
    rules = [dns.RewriteRule("sink.corp.test", "my-x-hub-control-plane")]
    aliases = [dns.AliasRule("ghes", "ghes.mockyard-system.svc.cluster.local")]

    def full(text: str) -> str:
        return egress_corefile(dns.patch_corefile(text, rules, aliases=aliases),
                               policy("block"), taken_zones=["sink.corp.test"])

    once = full(KIND_COREFILE)
    assert full(once) == once  # a second wire changes nothing (no CoreDNS restart)
    assert dns.managed_rules(once) == rules and dns.managed_aliases(once) == aliases


def test_search_domains_from_resolv_conf() -> None:
    text = "search dns.podman tail353b6.ts.net svc.cluster.local\nnameserver 10.89.1.1\n"
    assert search_domains(text) == ["dns.podman", "tail353b6.ts.net"]


def test_rules_script_fingerprint_modes_and_allow() -> None:
    allow = Allowlist.parse(["example.org", "203.0.113.0/24"])
    report = rules_script("report", ["10.100.0.0/16", "10.89.1.0/24"], allow)
    block = rules_script("block", ["10.100.0.0/16", "10.89.1.0/24"], allow)
    assert "REJECT" not in report and "-j REJECT --reject-with tcp-reset" in block
    assert "--hashlimit-name mockyard-tcp" in report and "LOG" not in report
    assert "iptables -A MOCKYARD-EGRESS -d 10.100.0.0/16 -j RETURN" in report
    assert "iptables -A MOCKYARD-EGRESS -d 203.0.113.0/24 -j RETURN" in report
    assert "getent ahostsv4 example.org" in report and "ip6tables -A MOCKYARD-EGRESS -d " \
        "fe80::/10 -j RETURN" in report
    assert "iptables -C FORWARD -j MOCKYARD-EGRESS 2>/dev/null || iptables -A FORWARD" in report
    fp = report.split('grep -q "mockyard-egress ')[1][:16]
    assert fp != block.split('grep -q "mockyard-egress ')[1][:16]
    assert rules_script("report", ["10.100.0.0/16", "10.89.1.0/24"], allow) == report
    off = rules_script("off", [], Allowlist())
    assert "-X MOCKYARD-EGRESS" in off and "hashlimit" not in off


LOG = """\
2026-11-13T07:00:00.100000000Z [INFO] plugin/reload: Running configuration SHA512 = ab
2026-11-13T07:00:01.000000001Z [INFO] 127.0.0.1:43889 - 1 "HINFO IN 54.38. udp 57 false 512" NOERROR qr,rd,ra 57 0.002s
2026-11-13T07:00:02.5Z [INFO] 10.100.0.9:57988 - 2 "A IN example.com.app.svc.cluster.local. udp 58 false 512" NXDOMAIN qr,aa,rd 151 0.0002s
2026-11-13T07:00:02.6Z [INFO] 10.100.0.9:57988 - 3 "A IN example.com.corp.example.com. udp 46 false 512" NXDOMAIN qr,rd,ra 46 0.001s
2026-11-13T07:00:02.7Z [INFO] 10.100.0.9:57988 - 4 "A IN example.com. udp 29 false 512" NOERROR qr,rd,ra 83 0.0005s
2026-11-13T07:00:02.8Z [INFO] 10.100.0.9:57988 - 5 "AAAA IN example.com. udp 29 false 512" NOERROR qr,rd,ra 29 0.0002s
2026-11-13T07:00:03Z [INFO] 10.100.0.1:5 - 6 "A IN pypi.org. tcp 29 false 512" NXDOMAIN qr,aa,rd 29 0.0001s
2026-11-13T07:00:04Z [INFO] 10.100.0.7:5 - 7 "A IN ghes.acme.test.corp.example.com. udp 29 false 512" NXDOMAIN qr,aa,rd 29 0.0001s
"""


def test_coredns_log_parsing_and_report_accumulation(tmp_path: Path) -> None:
    queries = parse_coredns_log(LOG)
    assert len(queries) == 7 and queries[2].name == "example.com.corp.example.com"
    assert queries[5].proto == "tcp" and queries[5].client == "10.100.0.1"
    pods = {"10.100.0.9": ("app", "worker-1"), "10.100.0.7": ("mockyard-system", "probe")}
    rep = EgressReport("ta", "block")
    p = policy("block")
    assert rep.add_queries("coredns-a", queries, p, pods, ["10.100.0.1"]) == 3
    by = {a.destination: a for a in rep.sorted_attempts()}
    assert set(by) == {"example.com", "pypi.org"}
    ex = by["example.com"]
    assert (ex.namespace, ex.pod, ex.count, ex.port, ex.protocol) == ("app", "worker-1", 2, 53,
                                                                       "udp")
    assert ex.first_seen == "2026-11-13T07:00:02.7Z" and ex.last_seen == "2026-11-13T07:00:02.8Z"
    assert not ex.blocked and ex.rcodes == ["NOERROR"]
    py = by["pypi.org"]
    assert py.pod == "node (or a hostNetwork pod)" and py.blocked and py.protocol == "tcp"
    # the same log again (a later collection overlapping by `--since-time`): nothing doubles
    assert rep.add_queries("coredns-a", queries, p, pods, ["10.100.0.1"]) == 0
    path = tmp_path / "ta.json"
    rep.save(path)
    again = EgressReport.load(path, "ta", "block")
    assert [a.to_dict() for a in again.sorted_attempts()] == [
        a.to_dict() for a in rep.sorted_attempts()]
    assert again.watermarks == {"coredns-a": "2026-11-13T07:00:04Z"}
    # a pod that has gone since keeps its name through the remembered IP
    assert again.source("10.100.0.9", {}, []) == ("app", "worker-1")


HASHLIMIT = """\
mockyard-tcp 86393 10.100.0.9:0->1.1.1.1:443 3580304993601190912 4074896245840166912 494780230800000000
mockyard-tcp 86398 10.89.1.2:0->104.20.23.154:80 3580591691258133504 4074896245840166912 494780230800000000
mockyard-other 86398 10.100.0.9:0->9.9.9.9:0 3085335784238985216 4074896245840166912 494780230800000000
garbage line
"""


def test_hashlimit_parsing_and_packet_deltas() -> None:
    flows = parse_hashlimit(HASHLIMIT)
    assert [(f.protocol, f.src, f.dst, f.port, f.packets) for f in flows] == [
        ("tcp", "10.100.0.9", "1.1.1.1", 443, 1),
        ("tcp", "10.89.1.2", "104.20.23.154", 80, 1),
        ("other", "10.100.0.9", "9.9.9.9", None, 2),
    ]
    rep = EgressReport("ta", "report")
    p = policy("report", ("104.20.23.0/24",))
    pods = {"10.100.0.9": ("app", "worker-1")}
    assert rep.add_flows(flows, p, pods, ["10.89.1.2"], "t1") == 2  # the allowlisted is skipped
    assert rep.add_flows(flows, p, pods, ["10.89.1.2"], "t2") == 0  # unchanged counters
    more = parse_hashlimit(HASHLIMIT.replace("3580304993601190912", "3085335784238985216"))
    rep.add_flows(more, p, pods, ["10.89.1.2"], "t3")
    a = next(x for x in rep.sorted_attempts() if x.destination == "1.1.1.1")
    assert (a.kind, a.count, a.first_seen, a.last_seen, a.blocked) == ("ip", 2, "t1", "t3",
                                                                       False)


def test_pod_ips_separates_host_network() -> None:
    data = {"items": [
        {"metadata": {"namespace": "app", "name": "w"}, "spec": {},
         "status": {"podIP": "10.100.0.9", "podIPs": [{"ip": "10.100.0.9"}]}},
        {"metadata": {"namespace": "kube-system", "name": "kube-proxy-x"},
         "spec": {"hostNetwork": True}, "status": {"podIP": "10.89.1.2"}},
        {"metadata": {"namespace": "app", "name": "pending"}, "spec": {}, "status": {}},
    ]}
    pods, host = pod_ips(data)
    assert pods == {"10.100.0.9": ("app", "w")} and host == ["10.89.1.2"]
