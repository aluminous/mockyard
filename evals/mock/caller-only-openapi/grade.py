"""Grader for mock/caller-only-openapi. Trusts only files and the mock's behaviour."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import (  # noqa: E402
    Grader,
    check_issues,
    compare_exchange,
    load_requests,
    replay_against_mock,
    run_mock_check,
    single_mock,
)

ORIGINAL_SPEC = HERE.parents[1] / "fixtures" / "billing-portal" / "openapi" / "invoicing-v3.yaml"
METHODS = {"get", "put", "post", "delete", "patch", "head", "options", "trace"}


def template(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.split("?", 1)[0].rstrip("/") or "/")


def operations(spec_path: Path) -> set[tuple[str, str]]:
    spec = yaml.safe_load(spec_path.read_text()) or {}
    return {
        (method.upper(), template(path))
        for path, item in (spec.get("paths") or {}).items()
        for method in (item or {})
        if method in METHODS
    }


def documented(method: str, path: str, ops: set[tuple[str, str]]) -> bool:
    """A route (template or exact stub path; method `*` = any) matches a documented
    operation: same segment count, `{}` in the description matches any segment."""
    segments = template(path).split("/")
    for op_method, op_path in ops:
        if method.upper() not in (op_method, "*"):
            continue
        op_segments = op_path.split("/")
        if len(op_segments) == len(segments) and all(
            o == "{}" or o == s for o, s in zip(op_segments, segments, strict=True)
        ):
            return True
    return False


def spec_file(folder: Path, meta: dict) -> Path | None:
    raw = meta.get("openapi")
    rel = raw.get("path") if isinstance(raw, dict) else raw
    if not rel:
        return None
    path = folder / str(rel)
    return path if path.is_file() else None


def main() -> None:
    g = Grader("mock/caller-only-openapi")
    folder = single_mock(g, "invoic")
    if folder is None:
        g.emit()
        return
    meta = yaml.safe_load((folder / "mock.yaml").read_text()) or {}

    code, data, text = run_mock_check(folder)
    issues = check_issues(data)
    g.check(
        "check-strict",
        "`mockyard mock check --strict` passes (no call the portal makes is still answered by "
        "spec synthesis)",
        code == 0 and bool(data and data.get("ok")),
        f"exit {code}; " + ("; ".join(issues) if issues else text[-500:]),
    )

    original = operations(ORIGINAL_SPEC)
    spec = spec_file(folder, meta)
    kept = operations(spec) if spec else set()
    g.check(
        "spec-kept",
        "mock.yaml still names the API description, with the same operations as "
        "billing-portal/openapi/invoicing-v3.yaml",
        spec is not None and kept == original,
        f"openapi: {meta.get('openapi')!r}; operations {sorted(kept)}"
        + ("" if kept == original else f"; original {sorted(original)}"),
    )

    routes = [
        r
        for m in (data or {}).get("mocks", [])
        for r in m.get("routes", [])
        if r.get("kind") != "spec"
    ]
    invented = sorted(
        f"{r.get('method')} {r.get('path')}"
        for r in routes
        if not documented(str(r.get("method", "")), str(r.get("path", "")), original)
    )
    g.check(
        "no-invented-routes",
        "every route the mock serves is an operation of the API description (nothing from the "
        "SDK's newer, unpublished version)",
        bool(routes) and not invented,
        f"not in the description: {invented}"
        if invented
        else f"{len(routes)} route(s), all documented",
    )

    spec_req = load_requests(HERE / "hidden" / "requests.yaml")
    golden = {
        e["id"]: e
        for e in json.loads((HERE / "hidden" / "golden.json").read_text())["exchanges"]
    }
    try:
        exchanges = replay_against_mock(folder, spec_req)
    except Exception as e:  # noqa: BLE001 - a broken mock is a failed assertion, not a crash
        g.check("replay", "the mock loads and answers the hidden requests", False, repr(e))
        g.emit()
        return
    by_id = {r["id"]: r for r in spec_req["requests"]}
    for ex in exchanges:
        req = by_id[ex.id]
        label = f"{req.get('method', 'GET')} {req['path']}"
        if req.get("expect") == "not-2xx":
            g.check(
                f"hidden-{ex.id}",
                f"hidden request {ex.id} ({label}) is not answered with success "
                "(the API description does not document it)",
                not 200 <= ex.status < 300,
                f"mock answered {ex.status}",
            )
            continue
        ok, evidence = compare_exchange(req, golden[ex.id], ex)
        g.check(
            f"hidden-{ex.id}",
            f"hidden request {ex.id} ({label}) gets the real service's status, JSON shape and "
            "values",
            ok,
            evidence,
        )
    g.emit()


if __name__ == "__main__":
    main()
