#!/usr/bin/env python3
"""Extract the GHES 3.16 OpenAPI subset the emulator implements.

Inputs: GitHub's published description (``github/rest-api-description``, pinned below) and the
emulator's route registry (``mockyard_emulators.ghes.rest``), the source of the operation list.

Outputs (both committed):

* ``fixtures/ghes/3.16/openapi-subset.json``: the implemented operations (parameters, request
  bodies, responses) plus every component they reference, with prose and examples stripped.
  Tests validate every JSON response against it, and every webhook payload against the
  ``x-webhooks`` entries listed in ``WEBHOOKS`` (copied with their header parameters).
* ``operations-3.16.json`` in the emulator's ``ghes/data``: method, path, operationId and docs URL
  of *every* operation in the description, so the emulator can name an unimplemented operation
  in its 501 answer.
* the operation table in ``docs/ghes.md`` (between the ``operations:begin/end`` markers).

Usage::

    uv run python scripts/ghes_openapi_subset.py --download   # fetch the pinned description
    uv run python scripts/ghes_openapi_subset.py              # regenerate both files
    uv run python scripts/ghes_openapi_subset.py --check      # exit 1 if they are stale
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "packages" / "emulators" / "src"
sys.path.insert(0, str(SRC))

SOURCE_REPO = "github/rest-api-description"
COMMIT = "e4d3628fe92ed2f26be5dd782f82701ae914c2bd"  # main @ 2026-11-12T14:27:17Z
SPEC_FILE = "descriptions/ghes-3.16/ghes-3.16.json"
SHA256 = "83834cc474cc6418fbc4a607fdbd84249de3c3d0b0cfa7669e612f3d6c38e301"
URL = f"https://raw.githubusercontent.com/{SOURCE_REPO}/{COMMIT}/{SPEC_FILE}"

SPEC_PATH = ROOT / ".tools" / "specs" / f"ghes-3.16-{COMMIT}.json"
SUBSET_PATH = ROOT / "fixtures" / "ghes" / "3.16" / "openapi-subset.json"
INDEX_PATH = SRC / "mockyard_emulators" / "ghes" / "data" / "operations-3.16.json"
DOCS_PREFIX = "https://docs.github.com/enterprise-server@3.16/rest/"
DOCS_PATH = ROOT / "docs" / "ghes.md"
BEGIN, END = "<!-- operations:begin -->", "<!-- operations:end -->"

WEBHOOKS: list[str] = [
    "push", "create", "delete", "ping",
    "pull-request-opened", "pull-request-edited", "pull-request-closed",
    "pull-request-reopened", "pull-request-synchronize",
    "issue-comment-created", "issue-comment-edited", "issue-comment-deleted",
    "installation-created", "installation-deleted",
    "check-run-created", "check-run-completed", "check-run-rerequested",
    "check-run-requested-action", "check-suite-requested", "check-suite-completed",
    "check-suite-rerequested", "status",
    "pull-request-labeled", "pull-request-unlabeled",
    "release-created", "release-published", "release-released", "release-prereleased",
    "release-edited", "release-unpublished", "release-deleted",
    "pull-request-review-submitted", "pull-request-review-dismissed",
]
"""``x-webhooks`` entries (event-action) the emulator delivers; their payload schemas and
header parameters go into the subset."""

DROP = frozenset({"description", "summary", "example", "examples", "externalDocs", "x-github",
                  "tags", "x-githubEnterpriseOverlays"})
METHODS = ("get", "put", "post", "patch", "delete", "head", "options")


def source() -> dict[str, str]:
    return {"repo": SOURCE_REPO, "commit": COMMIT, "file": SPEC_FILE, "sha256": SHA256}


def download() -> None:
    SPEC_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SPEC_PATH.with_suffix(".part")
    subprocess.run(["curl", "-sSfL", "-o", str(tmp), URL], check=True)
    digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
    if digest != SHA256:
        tmp.unlink()
        raise SystemExit(f"sha256 mismatch: got {digest}, expected {SHA256}")
    tmp.replace(SPEC_PATH)
    print(f"downloaded {SPEC_PATH.relative_to(ROOT)}")


def load_spec() -> dict[str, Any]:
    if not SPEC_PATH.exists():
        raise SystemExit(f"{SPEC_PATH.relative_to(ROOT)} missing: run with --download first")
    data = SPEC_PATH.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != SHA256:
        raise SystemExit(f"{SPEC_PATH.name}: sha256 {digest} != pinned {SHA256}")
    return json.loads(data)


def strip(node: Any, *, names: bool = False) -> Any:
    """Drop prose and examples. ``names``: the mapping's keys are names (properties, headers,
    response codes, media types), never keywords, so nothing is dropped at this level."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if not names and k in DROP:
                continue
            child_names = not names and k in (
                "properties", "headers", "responses", "content", "mapping", "patternProperties",

            )
            out[k] = strip(v, names=child_names)
        return out
    if isinstance(node, list):
        return [strip(v) for v in node]
    return node


def refs_in(node: Any, found: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            found.add(ref)
        for v in node.values():
            refs_in(v, found)
    elif isinstance(node, list):
        for v in node:
            refs_in(v, found)


def resolve(spec: dict[str, Any], ref: str) -> Any:
    node: Any = spec
    for part in ref.lstrip("#/").split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def build(spec: dict[str, Any], implemented: list[tuple[str, str, str]]) -> tuple[dict, dict]:
    paths: dict[str, dict[str, Any]] = {}
    all_ops = []
    by_key = {}
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method in METHODS and isinstance(op, dict) and "operationId" in op:
                docs = op.get("externalDocs", {}).get("url", "")
                if docs.startswith(DOCS_PREFIX):
                    docs = docs[len(DOCS_PREFIX) :]
                all_ops.append([method.upper(), path, op["operationId"], docs])
                by_key[(method.upper(), path)] = op
    for method, path, oid in implemented:
        op = by_key.get((method, path))
        if op is None or op["operationId"] != oid:
            raise SystemExit(f"registry: {method} {path} {oid} is not in the description")
        trimmed = {"operationId": oid}
        for key in ("parameters", "requestBody", "responses"):
            if key in op:
                trimmed[key] = strip(op[key], names=key == "responses")
        paths.setdefault(path, {})[method.lower()] = trimmed
    components: dict[str, dict[str, Any]] = {}
    pending: set[str] = set()
    refs_in(paths, pending)
    webhooks: dict[str, Any] = {}
    for key in WEBHOOKS:
        post = spec["x-webhooks"][key]["post"]
        webhooks[key] = {
            "operationId": post["operationId"],
            "parameters": strip(post.get("parameters", [])),
            "requestBody": strip(post["requestBody"]),
        }
    refs_in(webhooks, pending)
    done: set[str] = set()
    while pending:
        ref = pending.pop()
        if ref in done:
            continue
        done.add(ref)
        _, _, kind, name = ref.split("/", 3)
        value = strip(resolve(spec, ref))
        components.setdefault(kind, {})[name] = value
        refs_in(value, pending)
    components = {k: dict(sorted(v.items())) for k, v in sorted(components.items())}
    subset = {
        "openapi": spec["openapi"],
        "info": {"title": spec["info"]["title"], "version": spec["info"]["version"]},
        "x-mockyard": {
            "source": source(),
            "generated_by": "scripts/ghes_openapi_subset.py",
            "implemented": [list(t) for t in implemented],
            "webhooks": WEBHOOKS,
        },
        "paths": dict(sorted(paths.items())),
        "x-webhooks": webhooks,
        "components": components,
    }
    index = {"source": source(), "docs_prefix": DOCS_PREFIX, "operations": sorted(all_ops)}
    return subset, index


def docs_table(implemented: list[tuple[str, str, str]], index: dict[str, Any]) -> str:
    docs = {oid: url for _, _, oid, url in index["operations"]}
    rows = ["| operationId | Method | Path (under `/api/v3`) |", "|---|---|---|"]
    for method, path, oid in sorted(implemented, key=lambda t: (t[1], t[0])):
        link = f"[`{oid}`]({DOCS_PREFIX}{docs[oid]})" if docs.get(oid) else f"`{oid}`"
        rows.append(f"| {link} | {method} | `{path}` |")
    return "\n".join(rows)


def with_docs_table(text: str, table: str) -> str:
    if BEGIN not in text or END not in text:
        return text
    head, rest = text.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    return f"{head}{BEGIN}\n{table}\n{END}{tail}"


def dump(obj: Any) -> str:
    # One value per line without indentation: diffable, about 40% smaller than indent=1.
    return json.dumps(obj, indent=0, separators=(",", ":"), ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--download", action="store_true", help="fetch the pinned description")
    parser.add_argument("--check", action="store_true", help="exit 1 if outputs are stale")
    args = parser.parse_args(argv)
    if args.download:
        download()
        if not args.check:
            return 0
    from mockyard_emulators.ghes.rest import implemented_operations

    implemented = [tuple(t) for t in implemented_operations()]
    subset, index = build(load_spec(), implemented)  # type: ignore[arg-type]
    outputs = {SUBSET_PATH: dump(subset), INDEX_PATH: json.dumps(index, separators=(",", ":"))
               + "\n"}
    if DOCS_PATH.exists():
        outputs[DOCS_PATH] = with_docs_table(DOCS_PATH.read_text(), docs_table(implemented, index))
    if args.check:
        stale = [p for p, text in outputs.items() if not p.exists() or p.read_text() != text]
        for p in stale:
            print(f"stale: {p.relative_to(ROOT)}")
        return 1 if stale else 0
    for p, text in outputs.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        print(f"wrote {p.relative_to(ROOT)} ({len(text.encode()) // 1024} KiB)")
    print(f"{len(implemented)} implemented operations, {len(index['operations'])} in description")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
