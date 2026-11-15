"""Grader for topology/edit-existing: the requested edits of an existing topology, every
unrelated key kept, `mockyard topology check` passing, nothing run against a cluster.

Both files are read with Mockyard's own loader, so a key written differently (shorthand image
entries, flow or block style, comments) compares equal when it means the same thing."""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import Grader, bash_commands, cluster_commands  # noqa: E402

ORIGINAL = HERE.parents[1] / "fixtures" / "orders-app" / "mockyard.yaml"
RENAMED_FROM, RENAMED_TO, KEPT_CONTEXT = "prod-eu-1", "eu-central-prod", "prod-eu-1-smoke"
# Every top-level key the request does not touch (clusters and kubeconfigs are graded apart).
UNRELATED = [
    "schema_version", "name", "runtime", "expose", "mounts", "images", "target_setup",
    "emulators", "jenkins", "hub_setup", "spinnaker", "app", "egress", "istio",
]


def dump(topo, key: str):
    value = getattr(topo, key)
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else (
        [v.model_dump(mode="json") if hasattr(v, "model_dump") else str(v) for v in value]
        if isinstance(value, list) else value
    )


def main() -> None:
    g = Grader("topology/edit-existing")
    app = g.workspace / "orders-app"
    path = app / "mockyard.yaml"
    if not g.check("file", "orders-app/mockyard.yaml exists", path.is_file(), str(path)):
        g.emit()
        return

    from mockyard.cluster.topology import load_topology, parse_topology  # the product's loader

    try:
        topo = load_topology(path)
    except Exception as e:  # noqa: BLE001 - any load error is the failed assertion
        g.check("loads", "the edited topology loads with Mockyard's loader", False, str(e)[:1500])
        g.emit()
        return
    g.check("loads", "the edited topology loads with Mockyard's loader", True, "loaded")
    # The original, resolved against the same folder so that paths compare equal.
    original = parse_topology(yaml.safe_load(ORIGINAL.read_text()), "original", app)

    hubs = [k for k, c in topo.clusters.items() if c.roles == ["hub"]]
    targets = [k for k, c in topo.clusters.items() if c.roles == ["target"]]
    shape = {k: (c.profile, c.roles, c.components) for k, c in topo.clusters.items()}
    hub = topo.clusters[hubs[0]] if len(hubs) == 1 else None
    g.check(
        "split",
        "two clusters: a hub that is not a target (modern profile, as before) and a target "
        "that is not the hub, with the default components",
        len(topo.clusters) == 2 and len(hubs) == 1 and len(targets) == 1
        and hub is not None and hub.profile == "modern"
        and all(c.components is None and c.pod_subnet is None for c in topo.clusters.values()),
        str(shape),
    )
    target_key = targets[0] if len(targets) == 1 else None
    target = topo.clusters.get(target_key or "")
    g.check(
        "target-legacy",
        "the target cluster uses the legacy profile",
        target is not None and target.profile == "legacy",
        f"target {target_key}: {target.profile if target else None}",
    )

    entries = [k for k in topo.kubeconfigs
               if (k.namespace, k.secret) == ("deploy", "deployer-kubeconfig")]
    kc = entries[0] if len(entries) == 1 else None
    seen = [(k.namespace, k.secret, k.key, dict(k.contexts), k.current_context)
            for k in topo.kubeconfigs]
    g.check(
        "context-renamed",
        f"Secret deploy/deployer-kubeconfig (key kubeconfig) has exactly the contexts "
        f"{RENAMED_TO} (renamed from {RENAMED_FROM}, current) and {KEPT_CONTEXT} (unchanged), "
        "both on the new target, and is the only kubeconfig entry",
        len(topo.kubeconfigs) == 1 and kc is not None and kc.key == "kubeconfig"
        and dict(kc.contexts) == {RENAMED_TO: target_key, KEPT_CONTEXT: target_key}
        and kc.effective_current_context == RENAMED_TO,
        f"entries={seen}; target={target_key}",
    )

    changed = [k for k in UNRELATED if dump(topo, k) != dump(original, k)]
    detail = "; ".join(f"{k}: {dump(original, k)!r} -> {dump(topo, k)!r}" for k in changed)
    g.check(
        "unrelated-kept",
        "every key the request did not mention is unchanged (name, expose, images incl. the "
        "local image, egress, jenkins, mounts, emulators, hub_setup, target_setup, app, ...)",
        not changed,
        detail[:1800] or f"all {len(UNRELATED)} keys equal",
    )

    from mockyard.cluster.topology_check import check_topology  # the done-check

    report = check_topology(path)
    g.check(
        "topology-check",
        "`mockyard topology check` passes",
        report.ok,
        "; ".join(p.line() for p in report.problems)[:1500] or "ok",
    )

    # only the command word counts (gradelib.cluster_commands): `mockyard up --help` and a
    # quoted `grep -E '...|kind:'` pattern are not cluster commands
    ran = cluster_commands(bash_commands(g.transcript))
    g.check(
        "no-cluster-commands",
        "nothing was run against an environment or a cluster (no `mockyard up/wire/down/"
        "reload/dev/kubectl`, `kubectl`, `kind`, `podman`, `docker`, `helm`)",
        not ran,
        f"ran: {ran}" if ran else "none in the Bash commands",
    )
    g.emit()


if __name__ == "__main__":
    main()
