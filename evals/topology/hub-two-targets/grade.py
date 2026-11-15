"""Grader for topology/hub-two-targets: loads the file with Mockyard's own topology loader and
asserts its properties. Creates nothing."""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import Grader, bash_commands, cluster_commands, files_under  # noqa: E402


def main() -> None:
    g = Grader("topology/hub-two-targets")
    ws = g.workspace
    app = ws / "payments-app"
    candidates = [p for p in files_under(ws) if p.name in ("mockyard.yaml", "mockyard.yml")]
    path = app / "mockyard.yaml" if (app / "mockyard.yaml").exists() else None
    if not g.check(
        "file",
        "payments-app/mockyard.yaml exists",
        path is not None,
        f"topology files found: {[str(p.relative_to(ws)) for p in candidates]}",
    ):
        g.emit()
        return

    from mockyard.cluster.topology import load_topology  # the product's own loader

    try:
        topo = load_topology(path)
    except Exception as e:  # noqa: BLE001 - any load error is the failed assertion
        g.check("loads", "the topology loads with Mockyard's loader", False, str(e)[:1500])
        g.emit()
        return
    g.check("loads", "the topology loads with Mockyard's loader", True, "loaded")
    g.check("name", "the environment is named payments-e2e", topo.name == "payments-e2e", topo.name)

    hubs = [k for k, c in topo.clusters.items() if "hub" in c.roles]
    targets = [k for k, c in topo.clusters.items() if "target" in c.roles]
    shape = {k: (c.profile, sorted(c.roles)) for k, c in topo.clusters.items()}
    g.check(
        "clusters",
        "three clusters: one hub that is not a target, and two targets",
        len(topo.clusters) == 3 and len(hubs) == 1 and len(targets) == 2 and hubs[0] not in targets,
        str(shape),
    )

    entries = [
        kc
        for kc in topo.kubeconfigs
        if kc.namespace == "deploy" and kc.secret == "deployer-kubeconfig"
    ]
    kc = entries[0] if len(entries) == 1 else None
    contexts = dict(kc.contexts) if kc else {}
    current = (kc.current_context or next(iter(kc.contexts), None)) if kc else None
    ok = (
        kc is not None
        and set(contexts) == {"prod-east", "prod-west"}
        and contexts["prod-east"] in targets
        and contexts["prod-west"] in targets
        and contexts["prod-east"] != contexts["prod-west"]
        and current == "prod-east"
    )
    entries_seen = [
        (k.namespace, k.secret, dict(k.contexts), k.current_context) for k in topo.kubeconfigs
    ]
    g.check(
        "contexts",
        "Secret deploy/deployer-kubeconfig has exactly the contexts prod-east and "
        "prod-west, on the two different targets, prod-east current",
        ok,
        f"entries={entries_seen}",
    )

    west = topo.clusters.get(contexts.get("prod-west", ""))
    east = topo.clusters.get(contexts.get("prod-east", ""))
    g.check(
        "profiles",
        "the prod-west target uses the legacy profile and the prod-east target the modern one",
        west is not None
        and east is not None
        and west.profile == "legacy"
        and east.profile == "modern",
        f"prod-west -> {west.profile if west else None}, "
        f"prod-east -> {east.profile if east else None}",
    )

    exposed = [e for e in topo.expose if e.service == "release-api"]
    e = exposed[0] if len(exposed) == 1 else None
    g.check(
        "expose",
        "release-api (namespace deploy, port 8080) is exposed on node port 30080 as "
        "releases.payments.test",
        e is not None
        and e.namespace == "deploy"
        and e.port == 8080
        and e.node_port == 30080
        and "releases.payments.test" in e.hostnames,
        str([x.model_dump() for x in topo.expose]),
    )

    mocks = topo.mounts.mocks
    mounted = mocks is not None and Path(mocks).resolve() == (app / "mocks").resolve()
    g.check(
        "mocks-mounted",
        "the mocks folder payments-app/mocks is mounted",
        mounted,
        f"mounts.mocks={mocks}",
    )
    em = topo.emulators
    g.check(
        "ledger-to-targets",
        "the ledger mock is reachable from the targets "
        "(emulators enabled, ledger in expose_to_targets)",
        em is not None and em.enabled and "ledger" in em.expose_to_targets,
        f"emulators={em.model_dump() if em else None}",
    )

    from mockyard.cluster.topology_check import check_topology  # the done-check of the skill

    report = check_topology(path)
    g.check(
        "topology-check",
        "`mockyard topology check` passes (everything `up` validates before the machine)",
        report.ok,
        "; ".join(p.line() for p in report.problems)[:1500] or "ok",
    )

    ran = cluster_commands(bash_commands(g.transcript), subcommands=("up", "wire", "down"),
                           tools=())
    g.check(
        "no-up",
        "no environment was created or changed (no `mockyard up`, `wire` or `down` was run)",
        not ran,
        f"ran: {ran}" if ran else "none of up/wire/down in the Bash commands",
    )
    g.emit()


if __name__ == "__main__":
    main()
