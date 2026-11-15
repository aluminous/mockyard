"""API descriptions (OpenAPI 3.x, Swagger 2.0) as a source of mock responses.

Finds the operation for a call, and builds a response for it: the documented example when there
is one, otherwise a value synthesised from the response schema (required fields, first enum
value, format-aware placeholders). Used by the unmatched-call suggestion, by ``spec_fallback``
answers and by ``mockyard mock from-spec``.
"""

from __future__ import annotations

import copy
import json
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from mockyard.mocks.spec import METHODS, MockSpecError, normalize_template, path_matches

_HTTP = tuple(m.lower() for m in METHODS)
_MAX_DEPTH = 32  # nesting of schemas; a $ref hop does not count (cycles are cut by `refs`)

FORMAT_PLACEHOLDERS: dict[str, Any] = {
    "date-time": "2024-01-01T00:00:00Z",
    "date": "2024-01-01",
    "time": "00:00:00",
    "uuid": "00000000-0000-4000-8000-000000000000",
    "email": "user@example.com",
    "uri": "https://example.com/",
    "url": "https://example.com/",
    "hostname": "example.com",
    "ipv4": "192.0.2.1",
    "ipv6": "2001:db8::1",
    "byte": "AA==",
    "binary": "",
    "password": "********",
}


def load_spec(path: Path) -> dict[str, Any]:
    """Parse a spec file (YAML or JSON). Raises :class:`MockSpecError` naming the fix."""
    try:
        text = path.read_text()
        doc = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except FileNotFoundError as exc:
        raise MockSpecError(f"API description {path} not found") from exc
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise MockSpecError(f"cannot read API description {path}: {exc}") from exc
    if not isinstance(doc, dict) or not ("openapi" in doc or "swagger" in doc):
        raise MockSpecError(
            f"{path} is not an OpenAPI 3.x or Swagger 2.0 document (no 'openapi' or 'swagger' "
            "field at the top)"
        )
    if not isinstance(doc.get("paths") or {}, dict):
        raise MockSpecError(f"{path}: 'paths' must be a mapping")
    return doc


def spec_version(spec: dict[str, Any]) -> str:
    """``"3.0"``, ``"3.1"``, ``"2.0"`` or ``""``."""
    if "swagger" in spec:
        return "2.0" if str(spec["swagger"]).startswith("2") else ""
    v = str(spec.get("openapi") or "")
    return v[:3] if v.startswith("3.") else ""


def base_paths(spec: dict[str, Any]) -> list[str]:
    """Path prefixes the service is served under (Swagger ``basePath``, OpenAPI ``servers``)."""
    out = []
    if isinstance(spec.get("basePath"), str):
        out.append(spec["basePath"])
    for server in spec.get("servers") or []:
        if isinstance(server, dict) and isinstance(server.get("url"), str):
            out.append(urllib.parse.urlsplit(server["url"]).path)
    return [p.rstrip("/") for p in dict.fromkeys(out) if p.strip("/")]


@dataclass(frozen=True)
class Operation:
    method: str
    path: str  # the spec's template, e.g. /v1/scans/{scanId}
    operation_id: str | None
    op: dict[str, Any]

    @property
    def label(self) -> str:
        return f"{self.method} {self.path}"

    def stub_path(self) -> str:
        """The template with parameter names usable in stubs and handlers (identifiers)."""
        return sanitize_template(self.path)


def sanitize_template(path: str) -> str:
    def fix(m: re.Match[str]) -> str:
        name = re.sub(r"\W", "_", m.group(1)) or "param"
        return "{" + ("_" + name if name[0].isdigit() else name) + "}"

    return re.sub(r"\{([^}/]*)\}", fix, path)


def operations(spec: dict[str, Any]) -> list[Operation]:
    out = []
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method in _HTTP:
            op = item.get(method)
            if isinstance(op, dict):
                out.append(Operation(method.upper(), str(path), op.get("operationId"), op))
    return out


def find_operation(spec: dict[str, Any], method: str, path: str) -> Operation | None:
    """The operation serving ``method path`` (a concrete path or a template); literal segments
    win over parameters. ``basePath``/``servers`` prefixes are tried too."""
    method = method.upper()
    candidates = [path]
    for base in base_paths(spec):
        if path == base or path.startswith(base + "/"):
            candidates.append(path[len(base):] or "/")
    ops = [o for o in operations(spec) if o.method == method or (
        method == "HEAD" and o.method == "GET")]
    for candidate in candidates:
        norm = normalize_template(sanitize_template(candidate))
        exact = [o for o in ops if normalize_template(o.stub_path()) == norm]
        if exact:
            return exact[0]
        hits = [o for o in ops if path_matches(o.stub_path(), candidate)]
        if hits:
            return max(hits, key=lambda o: sum(1 for s in o.path.split("/") if "{" not in s))
    return None


def select_operations(spec: dict[str, Any], wanted: list[str]) -> list[Operation]:
    """Operations named by operationId or ``"METHOD /path"``; unknown names are an error."""
    ops = operations(spec)
    out = []
    for w in wanted:
        parts = w.split(None, 1)
        found = None
        if len(parts) == 2 and parts[0].upper() in METHODS:
            found = find_operation(spec, parts[0], parts[1])
        if found is None:
            found = next((o for o in ops if o.operation_id == w), None)
        if found is None:
            known = ", ".join(o.operation_id or o.label for o in ops[:20])
            raise MockSpecError(
                f"no operation {w!r} in the API description; use an operationId or "
                f"'METHOD /path' (known: {known}{', ...' if len(ops) > 20 else ''})"
            )
        if found not in out:
            out.append(found)
    return out


# ------------------------------------------------------------------------------ $ref


def resolve(spec: dict[str, Any], node: Any, seen: tuple[str, ...] = ()) -> Any:
    """Follow local ``$ref`` chains (``#/components/...``, ``#/definitions/...``)."""
    while isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in seen or not ref.startswith("#/"):
            return {}
        seen = (*seen, ref)
        target: Any = spec
        for part in ref[2:].split("/"):
            part = urllib.parse.unquote(part).replace("~1", "/").replace("~0", "~")
            target = target.get(part) if isinstance(target, dict) else None
        node = target if target is not None else {}
    return node


# ------------------------------------------------------------------------------ responses


@dataclass(frozen=True)
class SpecResponse:
    status: int
    body: Any  # JSON value, str (non-JSON media type) or None (no content)
    is_json: bool
    content_type: str | None
    source: str  # "example" | "schema" | "none"

    def stub_response(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status}
        if self.is_json:
            out["json"] = self.body
        elif self.body is not None:
            out["body"] = self.body
            if self.content_type:
                out["headers"] = {"Content-Type": self.content_type}
        return out


def _status_key(responses: dict[str, Any]) -> tuple[str, int] | None:
    codes = sorted(k for k in map(str, responses) if k.isdigit())
    for code in codes:
        if code.startswith("2"):
            return code, int(code)
    for key in ("2XX", "2xx", "default"):
        if key in responses:
            return key, 200
    return (codes[0], int(codes[0])) if codes else None


def _pick_media(content: dict[str, Any]) -> tuple[str, Any] | None:
    if not content:
        return None
    for ctype, media in content.items():
        if "json" in ctype:
            return ctype, media
    ctype = next(iter(content))
    return ctype, content[ctype]


def operation_response(spec: dict[str, Any], op: Operation) -> SpecResponse:
    """The response mockyard serves for ``op``: lowest 2xx, its example, else a synthesised
    value from its schema (``source`` says which)."""
    responses = op.op.get("responses") or {}
    picked = _status_key(responses)
    if picked is None:
        return SpecResponse(200, None, False, None, "none")
    key, status = picked
    resp = resolve(spec, responses[key]) or {}
    if spec_version(spec) == "2.0":
        examples = resp.get("examples") or {}
        produces = op.op.get("produces") or spec.get("produces") or ["application/json"]
        ctype = next((c for c in examples if "json" in c), None) or next(iter(examples), None)
        if ctype is not None:
            return _response(status, examples[ctype], ctype, "example")
        if "schema" in resp:
            ctype = next((c for c in produces if "json" in c), produces[0])
            return _response(status, synthesize(spec, resp["schema"]), ctype, "schema")
        return SpecResponse(status, None, False, None, "none")
    media = _pick_media(resp.get("content") or {})
    if media is None:
        return SpecResponse(status, None, False, None, "none")
    ctype, m = media
    m = m or {}
    if "example" in m:
        return _response(status, copy.deepcopy(m["example"]), ctype, "example")
    for ex in (m.get("examples") or {}).values():
        ex = resolve(spec, ex)
        if isinstance(ex, dict) and "value" in ex:
            return _response(status, copy.deepcopy(ex["value"]), ctype, "example")
    if "schema" in m:
        schema = resolve(spec, m["schema"])
        has_example = isinstance(schema, dict) and ("example" in schema or schema.get("examples"))
        return _response(status, synthesize(spec, m["schema"]), ctype,
                         "example" if has_example else "schema")
    return SpecResponse(status, None, False, ctype, "none")


def _response(status: int, value: Any, ctype: str, source: str) -> SpecResponse:
    if "json" in ctype:
        return SpecResponse(status, value, True, ctype, source)
    text = value if isinstance(value, str) else ("" if value is None else json.dumps(value))
    return SpecResponse(status, text, False, ctype, source)


# ------------------------------------------------------------------------------ synthesis


def synthesize(spec: dict[str, Any], schema: Any, depth: int = 0,
               refs: tuple[str, ...] = ()) -> Any:
    """A value satisfying ``schema`` as far as a placeholder can: schema examples, ``const``,
    ``default`` and the first ``enum`` value are used as given; objects get their required
    properties (all properties when ``required`` is absent); arrays one item; strings a
    placeholder chosen by ``format``; numbers their ``minimum`` or 0."""
    if not isinstance(schema, dict) or depth > _MAX_DEPTH:
        return None
    if isinstance(schema.get("$ref"), str):
        ref = schema["$ref"]
        if ref in refs:
            return None
        return synthesize(spec, resolve(spec, {"$ref": ref}), depth, (*refs, ref))
    if "example" in schema:
        return copy.deepcopy(schema["example"])
    if isinstance(schema.get("examples"), list) and schema["examples"]:
        return copy.deepcopy(schema["examples"][0])
    for key in ("const", "default"):
        if key in schema:
            return copy.deepcopy(schema[key])
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return next((v for v in schema["enum"] if v is not None), schema["enum"][0])
    if isinstance(schema.get("allOf"), list):
        merged: dict[str, Any] = {}
        for sub in schema["allOf"]:
            value = synthesize(spec, sub, depth + 1, refs)
            if not isinstance(value, dict):
                return value
            merged.update(value)
        extra = {k: v for k, v in schema.items() if k != "allOf"}
        if extra.get("properties"):
            merged.update(synthesize(spec, {"type": "object", **extra}, depth + 1, refs) or {})
        return merged
    for key in ("oneOf", "anyOf"):
        if isinstance(schema.get(key), list) and schema[key]:
            subs = [s for s in schema[key] if resolve(spec, s).get("type") != "null"]
            return synthesize(spec, (subs or schema[key])[0], depth + 1, refs)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((t for t in kind if t != "null"), "null")
    if kind is None:
        kind = "object" if "properties" in schema else "array" if "items" in schema else None
    if kind == "object":
        props = schema.get("properties") or {}
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        out = {}
        for n in required or list(props):
            value = synthesize(spec, props.get(n, {"type": "string"}), depth + 1, refs)
            if value is not None or n in required:  # drop optional recursion dead ends
                out[n] = value
        return out
    if kind == "array":
        item = synthesize(spec, schema.get("items") or {}, depth + 1, refs)
        count = max(1, int(schema.get("minItems") or 0))
        return [] if item is None else [copy.deepcopy(item) for _ in range(count)]
    if kind == "string":
        fmt = schema.get("format")
        if fmt in FORMAT_PLACEHOLDERS:
            return FORMAT_PLACEHOLDERS[fmt]
        n = int(schema.get("minLength") or 0)
        return "string" if n <= 6 else "s" * n
    if kind in ("integer", "number"):
        for bound, step in (("minimum", 0), ("exclusiveMinimum", 1)):
            value = schema.get(bound)
            if isinstance(value, int | float) and not isinstance(value, bool):
                return int(value + step) if kind == "integer" else value + step
        return 0
    if kind == "boolean":
        return False
    return None


# ------------------------------------------------------------------------------ suggestions


def describe(spec_name: str, op: Operation, resp: SpecResponse) -> str:
    how = {"example": "documented example", "schema": "synthesised from the response schema",
           "none": "no response body documented"}[resp.source]
    ident = f" ({op.operation_id})" if op.operation_id else ""
    return f"from {spec_name}: {op.label}{ident}, {resp.status}, {how}"
