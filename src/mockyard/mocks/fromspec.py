"""``mockyard mock from-spec``: propose ``stubs.yaml`` entries from the mock's API description."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from mockyard.mocks import openapi
from mockyard.mocks.loader import load_mock
from mockyard.mocks.spec import MockSpecError, templates_overlap
from mockyard.mocks.yamledit import append_list_items

STUBS_HEADER = """\
# Static responses (lower priority than handlers in mock.py). Reference: docs/mocks.md
stubs: []
"""


def from_spec(folder: Path, wanted: list[str] | None = None, *, write: bool = False
              ) -> dict[str, Any]:
    """Stubs for the selected operations (all when ``wanted`` is empty) that no handler or stub
    serves yet: the documented example, else a value synthesised from the response schema."""
    loaded = load_mock(folder)
    try:
        config = loaded.config
        if not config.openapi:
            raise MockSpecError(
                f"mock {config.name!r} has no 'openapi' in mock.yaml; copy the API description "
                "into the mock folder and add `openapi: <file>` (or create the mock with "
                f"`mockyard mock new {config.name} --openapi <file>`)"
            )
        if loaded.spec is None:
            raise MockSpecError(loaded.spec_error or f"cannot read {config.openapi}")
        spec = loaded.spec
        ops = openapi.select_operations(spec, wanted) if wanted else openapi.operations(spec)
        served = [(m, p) for m, p in loaded.routes()]
        served += [(s.pattern.method or "*", s.pattern.path) for s in loaded.stubs]
        proposals, skipped, items = [], [], []
        for op in ops:
            hit = next((f"{m} {p}" for m, p in served
                        if m in ("*", op.method) and templates_overlap(p, op.stub_path())), None)
            if hit:
                skipped.append({"operation": op.label, "served_by": hit})
                continue
            resp = openapi.operation_response(spec, op)
            entry = {"method": op.method, "path": op.stub_path(),
                     "response": resp.stub_response()}
            note = openapi.describe(config.openapi, op, resp)
            review = resp.source == "schema"
            proposals.append({"operation": op.label, "operation_id": op.operation_id,
                              "status": resp.status, "source": resp.source, "review": review,
                              "stub": entry})
            items.append(([note] + (["REVIEW: placeholder values; replace with realistic "
                                     "ones from the service's docs or tests"] if review else []),
                          entry))
        version = openapi.spec_version(spec)
        result: dict[str, Any] = {
            "ok": True,
            "mock": config.name,
            "spec": config.openapi,
            "spec_version": version or "unknown",
            "proposals": proposals,
            "skipped": skipped,
            "stubs_yaml": "".join(
                "".join(f"# {c}\n" for c in comments)
                + yaml.safe_dump([e], sort_keys=False, default_flow_style=False,
                                 allow_unicode=True, width=100)
                for comments, e in items),
            "spec_fallback": config.spec_fallback,
        }
    finally:
        loaded.unload()
    if write and items:
        path = folder / "stubs.yaml"
        text = path.read_text() if path.is_file() else STUBS_HEADER
        new_text = append_list_items(text, "stubs", items)
        kept = new_text is not None
        if new_text is None:
            raw = yaml.safe_load(text) or {}
            raw["stubs"] = list(raw.get("stubs") or []) + [e for _, e in items]
            new_text = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
        path.write_text(new_text)
        result["write"] = {"file": str(path), "added": len(items), "comments_kept": kept}
    name = result["mock"]
    nxt = []
    if not write and proposals:
        nxt.append(f"review, then `mockyard mock from-spec {name} --write` (add --operation "
                   "<operationId or 'METHOD /path'> to pick some)")
    if write and proposals:
        nxt.append("replace placeholder values marked REVIEW in stubs.yaml")
        nxt.append(f"`mockyard mock check {name}` validates the stubs against the spec")
    if result["spec_fallback"]:
        nxt.append("set `spec_fallback: false` in mock.yaml once every call the application "
                   "makes has a stub or handler (check --strict flags calls still synthesised)")
    if version == "2.0":
        nxt.append("Swagger 2.0: examples, schemas and $ref under definitions are used; "
                   "convert to OpenAPI 3 if something is missing")
    result["next"] = nxt
    return result
