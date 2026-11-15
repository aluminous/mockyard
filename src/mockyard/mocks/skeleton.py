"""Ready-to-paste fixes for an unmatched call: a Python handler and a ``stubs.yaml`` entry."""

from __future__ import annotations

import json
import pprint
import re
from typing import Any

import yaml

_ID_LIKE = re.compile(
    r"^(?:\d+|[0-9a-f]{8,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[A-Za-z]+[-_]\d+)$",
    re.IGNORECASE,
)


def guess_template(path: str) -> tuple[str, list[str]]:
    """``/v1/scans/scan-3/log`` -> (``/v1/scans/{scan_id}/log``, ``["scan_id"]``)."""
    segments = path.strip("/").split("/") if path.strip("/") else []
    out, params = [], []
    for i, seg in enumerate(segments):
        if _ID_LIKE.match(seg):
            prev = segments[i - 1] if i else "item"
            base = re.sub(r"[^a-z0-9]+", "_", prev.lower()).strip("_") or "item"
            base = base[:-1] if base.endswith("s") and len(base) > 1 else base
            name = f"{base}_id"
            while name in params:
                name += "_"
            params.append(name)
            out.append("{" + name + "}")
        else:
            out.append(seg)
    return "/" + "/".join(out), params


def function_name(method: str, path: str) -> str:
    words = [w for w in re.split(r"[^a-z0-9]+", path.lower()) if w and not w.startswith("{")]
    return "_".join([method.lower(), *words]) or method.lower()


def _template_params(template: str) -> list[str]:
    return re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[a-z]+)?\}", template)


def handler_skeleton(
    method: str,
    path: str,
    body: Any,
    *,
    template: str | None = None,
    response: dict[str, Any] | None = None,
    comment: str | None = None,
) -> str:
    """A handler for ``method path``. With ``template``/``response`` (from an API description)
    the route and the returned value come from there instead of a guess and ``{}``."""
    if template is None:
        template, params = guess_template(path)
    else:
        params = _template_params(template)
    name = function_name(method, template)
    args = "".join(f", {p}: str" for p in params)
    lines = [f'@mock.{method.lower()}("{template}")']
    if method in ("POST", "PUT", "PATCH") and body is not None:
        observed = json.dumps(body)[:200] if not isinstance(body, str) else repr(body[:200])
        lines += [
            f"async def {name}(request{args}):",
            "    body = await request.json()" if not isinstance(body, str)
            else "    body = (await request.body()).decode()",
            f"    # observed request body: {observed}",
        ]
    else:
        lines.append(f"def {name}(request{args}):")
    if response is None:
        lines += [
            "    # TODO: return what the real service returns (read its handler and tests)",
            "    return {}, 200",
        ]
    else:
        value = response.get("json", response.get("body"))
        lines.append(f"    # {comment or 'from the API description'}; adjust to the flow")
        rendered = pprint.pformat(value, width=88, sort_dicts=False).splitlines()
        lines.append(f"    return {rendered[0]}" + ("" if len(rendered) > 1
                                                       else f", {response['status']}"))
        if len(rendered) > 1:
            lines += [" " * 11 + ln for ln in rendered[1:]]
            lines[-1] += f", {response['status']}"
    return "\n".join(lines) + "\n"


def stub_entry(method: str, path: str, response: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"method": method, "path": path,
            "response": response if response is not None else {"status": 200, "json": {}}}


def stub_yaml(entry: dict[str, Any]) -> str:
    """The entry as a ``stubs:`` list item, ready to paste under ``stubs:``."""
    return yaml.safe_dump([entry], sort_keys=False, default_flow_style=False)


def suggestion(
    mock: str,
    method: str,
    path: str,
    body: Any,
    *,
    spec: dict[str, Any] | None = None,
    spec_name: str = "openapi",
) -> dict[str, Any]:
    """Ready-to-paste fixes. When the mock has an API description that documents this call,
    the route template and the response (example, else synthesised from the schema) come from
    it, and ``from_spec`` says so."""
    files = {"handler": f"mocks/{mock}/mock.py", "stub": f"mocks/{mock}/stubs.yaml"}
    if spec is not None:
        from mockyard.mocks import openapi

        op = openapi.find_operation(spec, method, path)
        if op is not None:
            resp = openapi.operation_response(spec, op)
            note = openapi.describe(spec_name, op, resp)
            response = resp.stub_response()
            entry = stub_entry(method, op.stub_path(), response)
            return {
                "handler": handler_skeleton(method, path, body, template=op.stub_path(),
                                            response=response, comment=note),
                "stub": entry,
                "stub_yaml": f"# {note}\n" + stub_yaml(entry),
                "files": files,
                "from_spec": {"operation": op.label, "operation_id": op.operation_id,
                              "status": resp.status, "source": resp.source},
            }
    entry = stub_entry(method, path)
    return {
        "handler": handler_skeleton(method, path, body),
        "stub": entry,
        "stub_yaml": stub_yaml(entry),
        "files": files,
    }
