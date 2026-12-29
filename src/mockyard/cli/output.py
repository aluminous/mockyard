"""Plain-text rendering for the CLI."""

from __future__ import annotations

from collections.abc import Sequence

from mockyard.cluster.status import Check, EnvironmentStatus

_MARK = {"ok": "ok", "warn": "WARN", "fail": "FAIL"}


def table(rows: Sequence[Sequence[str]]) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join(
        "  ".join(cell.ljust(w) for cell, w in zip(r, widths, strict=True)).rstrip() for r in rows
    )


def print_status(st: EnvironmentStatus) -> None:
    if not st.exists:
        print(f"environment {st.name}: not created")
        if st.hint:
            print(f"hint: {st.hint}")
        return
    state = "healthy" if st.healthy else "UNHEALTHY"
    net = st.network if st.network_exists else f"{st.network} (missing)"
    print(f"environment {st.name}: {state}  network {net}")
    rows = [["CLUSTER", "KIND NAME", "ROLES", "CONTAINER", "API", "NODE", "CHECKS"]]
    for c in st.clusters:
        passed = sum(1 for k in c.checks if k.ok)
        rows.append(
            [
                c.key,
                c.name,
                ",".join(c.roles),
                c.container,
                "ok" if c.api_ready else "-",
                "Ready" if c.node_ready else "-",
                f"{passed}/{len(c.checks)}",
            ]
        )
    print(table(rows))
    for c in st.clusters:
        for k in c.checks:
            if k.level == "warn":
                print(f"  {_MARK[k.level]:4}  {c.key}: {k.name}: {k.detail}")
    for c in st.clusters:
        if c.paused:
            print(f"  paused  {c.key}: unreachable on purpose; `mockyard cluster {c.key} "
                  "resume` brings it back")
    for w in [*st.wiring, *st.host]:
        print(f"  {_MARK[w.level]:4}  {w.name}: {w.detail}")
    problems = st.problems()
    if problems:
        print("problems:")
        for p in problems:
            print(f"  - {p}")
    if st.hint:
        print(f"hint: {st.hint}")


def print_checks(checks: Sequence[Check]) -> None:
    rows = [[_MARK[c.level], c.name, c.detail] for c in checks]
    print(table(rows))
