"""Grader for mock/from-source-spring. Trusts only files and the mock's behaviour."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import Grader, check_hidden, check_strict, single_mock  # noqa: E402

# The calls shipping-app makes (generated ShipmentsApi.kt), as method + template shape.
APP_CALLS = {
    ("POST", "/api/v1/shipments"),
    ("GET", "/api/v1/shipments/{}"),
    ("GET", "/api/v1/shipments"),
    ("POST", "/api/v1/shipments/{}/cancel"),
}


def template(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.split("?", 1)[0].rstrip("/") or "/")


def main() -> None:
    g = Grader("mock/from-source-spring")
    folder = single_mock(g, "fulfillment")
    if folder is None:
        g.emit()
        return
    meta = yaml.safe_load((folder / "mock.yaml").read_text()) or {}
    check_strict(g, folder)

    upstream = meta.get("upstream") or {}
    paths = [
        p.get("path", "") if isinstance(p, dict) else str(p) for p in upstream.get("paths") or []
    ]
    stamped = [p for p in upstream.get("paths") or [] if isinstance(p, dict) and p.get("sha256")]
    repo_ok = "fulfillment-service" in str(upstream.get("repo", ""))
    g.check(
        "provenance",
        "mock.yaml records the Spring source it was derived from "
        "(upstream repo fulfillment-service, ShipmentController.java among the stamped paths)",
        repo_ok
        and any(p.endswith("ShipmentController.java") for p in paths)
        and len(stamped) == len(paths),
        f"repo={upstream.get('repo')!r} paths={paths} stamped={len(stamped)}/{len(paths)}",
    )

    calls = {
        (str(c.get("method", "")).upper(), template(str(c.get("path", ""))))
        for c in meta.get("client_calls") or []
        if isinstance(c, dict)
    }
    missing = sorted(APP_CALLS - calls)
    g.check(
        "client-calls",
        "client_calls lists the four calls the shipping app makes",
        not missing,
        f"missing {missing}; has {sorted(calls)}",
    )

    check_hidden(g, folder, HERE)
    g.emit()


if __name__ == "__main__":
    main()
